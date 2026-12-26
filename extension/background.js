(function () {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : chrome;
  const bootstrapper = globalThis.FloorWatchBootstrapper;
  const { extractTabSearchId, decodeGzipSearchId } = globalThis.FloorWatchDomains;
  const tabState = globalThis.FloorWatchTabState;
  const { tryFetchSearchIds, handleRefreshSoldIds } = globalThis.FloorWatchSearchClient;
  const soldVerifier = globalThis.FloorWatchSoldVerifier;
  const { buildStratifiedIds } = globalThis.FloorWatchStratified;
  const streamTap = globalThis.FloorWatchStreamTap;
  const logger = globalThis.FloorWatchLogger;
  const liveMonitor = globalThis.FloorWatchLiveMonitor;
  const rl = globalThis.FloorWatchRateLimit;
  const sharedPacer = rl && typeof rl.getSharedPacer === "function" ? rl.getSharedPacer() : null;
  const gatherQueue = globalThis.FloorWatchGatherQueue
    ? globalThis.FloorWatchGatherQueue.createGatherQueue({
        pacer: sharedPacer,
        activeBootstrapUrls: bootstrapper && bootstrapper.activeBootstrapUrls,
        searchClient: globalThis.FloorWatchSearchClient,
        logger,
        storage: ext.storage && ext.storage.local ? ext.storage.local : null,
        backendUrl: globalThis.FloorWatchConstants && globalThis.FloorWatchConstants.BACKEND_BASE_URL,
      })
    : null;
  const periodicSweep = globalThis.FloorWatchPeriodicSweep
    ? globalThis.FloorWatchPeriodicSweep.createPeriodicSweep({
        queue: gatherQueue,
        soldVerifier,
        pacer: sharedPacer,
        logger,
        storage: ext.storage && ext.storage.local ? ext.storage.local : null,
        backendUrl: globalThis.FloorWatchConstants && globalThis.FloorWatchConstants.BACKEND_BASE_URL,
      })
    : null;

  function broadcastProgress(progress) {
    try {
      const p = ext.runtime.sendMessage({ type: "BOOTSTRAP_PROGRESS", progress });
      if (p && typeof p.catch === "function") p.catch(() => {});
    } catch (_) {}
  }

  async function seedSearchMeta(message, existingMeta) {
    const resolved = await tabState.resolveTabState(message.tabId);
    const seedMeta = existingMeta || (resolved.search
      ? tabState.synthesizeMeta({
          searchId: resolved.search.searchId,
          urlSearchId: extractTabSearchId(resolved.tabUrl),
          league: resolved.search.league,
          origin: resolved.search.origin,
          apiPrefix: resolved.search.apiPrefix || "/api/trade2",
          searchEndpointUrl: resolved.search.searchEndpointUrl || "",
          searchUrl: resolved.search.searchUrl,
          directLive: resolved.search.directLive,
        })
      : null);
    if (!seedMeta) return { meta: null, seedPriceResult: null };
    const fetched = await tryFetchSearchIds(seedMeta);
    if (!fetched || fetched.resultIds.length === 0) return { meta: existingMeta, seedPriceResult: null };
    const origUrlId = seedMeta.urlSearchId || seedMeta.searchId;
    if (fetched.searchId && fetched.searchId !== seedMeta.searchId) {
      seedMeta.urlSearchId = origUrlId;
      seedMeta.searchId = fetched.searchId;
    }
    if (fetched.origin) seedMeta.origin = fetched.origin;
    if (fetched.apiPrefix) seedMeta.apiPrefix = fetched.apiPrefix;
    if (fetched.searchEndpointUrl) seedMeta.searchEndpointUrl = fetched.searchEndpointUrl;
    seedMeta.resultIds = fetched.resultIds;
    seedMeta.total = fetched.total;
    seedMeta.directLive = false;
    seedMeta.updatedAt = new Date().toISOString();
    tabState.searchCache.set(seedMeta.searchId, seedMeta);
    if (seedMeta.urlSearchId && seedMeta.urlSearchId !== seedMeta.searchId) {
      tabState.searchCache.set(seedMeta.urlSearchId, seedMeta);
    }
    if (typeof message.tabId === "number" && message.tabId >= 0) {
      tabState.tabSearches.set(message.tabId, seedMeta);
    }
    await tabState.saveCacheToSession();
    return { meta: seedMeta, seedPriceResult: fetched };
  }

  async function handleStartBootstrap(message) {
    if (!bootstrapper) return { started: false, error: "Bootstrapper unavailable." };
    await tabState.loadCacheFromSession();
    const searchId = message.searchId;
    let meta =
      (searchId && tabState.searchCache.get(searchId)) ||
      (typeof message.tabId === "number" ? tabState.tabSearches.get(message.tabId) : null);
    let seedPriceResult = null;
    if ((!meta || !Array.isArray(meta.resultIds) || meta.resultIds.length === 0) && searchId) {
      const seeded = await seedSearchMeta(message, meta);
      meta = seeded.meta;
      seedPriceResult = seeded.seedPriceResult;
    }
    if (!meta || !Array.isArray(meta.resultIds) || meta.resultIds.length === 0) {
      return {
        started: false,
        error: "No cached listing IDs yet. Click 'Reload Search Tab' (or press Search on the page) to capture IDs.",
      };
    }
    const currentStatus = bootstrapper.getStatus();
    if (
      currentStatus.status === "running" ||
      currentStatus.status === "waiting" ||
      currentStatus.status === "uploading"
    ) {
      return { started: false, error: "A bootstrap is already running.", status: currentStatus };
    }
    const sampleMode = typeof message.sampleMode === "string" ? message.sampleMode : "balanced";
    let uploadIds = meta.resultIds;
    let fetchEntries = null;
    let trackingIds = meta.resultIds;
    let resultTotal = typeof meta.total === "number" ? meta.total : null;
    let bootOrigin = meta.origin;
    let bootApiPrefix = meta.apiPrefix || "/api/trade2";
    if (sampleMode !== "page") {
      const strat = await buildStratifiedIds(meta, sampleMode, message.maxItems, seedPriceResult);
      if (strat && strat.resultIds.length > 0) {
        uploadIds = strat.resultIds;
        fetchEntries = strat.fetchEntries;
        trackingIds = strat.allResultIds;
        resultTotal = strat.resultTotal;
        if (strat.origin) { bootOrigin = strat.origin; meta.origin = strat.origin; }
        if (strat.apiPrefix) { bootApiPrefix = strat.apiPrefix; meta.apiPrefix = strat.apiPrefix; }
        if (strat.searchEndpointUrl) meta.searchEndpointUrl = strat.searchEndpointUrl;
      }
    }
    bootstrapper
      .startBootstrap({
        searchId: meta.searchId,
        label: message.label || `${meta.league || "PoE2"} - ${meta.searchId}`,
        league: meta.league,
        origin: bootOrigin,
        apiPrefix: bootApiPrefix,
        searchUrl: meta.searchUrl,
        resultIds: uploadIds,
        fetchEntries,
        allResultIdsOverride: trackingIds,
        resultTotal,
        maxItems: message.maxItems,
        onProgress: broadcastProgress,
      })
      .catch(() => {});
    return { started: true, status: bootstrapper.getStatus() };
  }

  async function handleMessage(message, sender) {
    if (!message || typeof message.type !== "string") return { error: "Invalid message." };
    switch (message.type) {
      case "REFRESH_SOLD_IDS":
        try {
          return await handleRefreshSoldIds(message);
        } catch (err) {
          return { ok: false, error: err instanceof Error ? err.message : String(err) };
        }
      case "VERIFY_SOLD_LISTINGS":
        try {
          if (!soldVerifier) return { ok: false, error: "Sold verifier unavailable." };
          await tabState.loadCacheFromSession();
          const searchId = message.searchId;
          let meta =
            (searchId && tabState.searchCache.get(searchId)) ||
            (typeof message.tabId === "number" ? tabState.tabSearches.get(message.tabId) : null);
          if (!meta && typeof message.tabId === "number") {
            const resolved = await tabState.resolveTabState(message.tabId);
            if (resolved && resolved.search) meta = resolved.search;
          }
          const targetId = searchId || (meta && meta.searchId) || "";
          if (!targetId) return { ok: false, error: "No active trade search found." };
          return await soldVerifier.verifySoldListings({
            searchId: targetId,
            origin: message.origin || (meta && meta.origin) || undefined,
            apiPrefix: message.apiPrefix || (meta && meta.apiPrefix) || undefined,
            limit: message.limit,
          });
        } catch (err) {
          return { ok: false, error: err instanceof Error ? err.message : String(err) };
        }
      case "GET_TAB_STATE": {
        const state = await tabState.resolveTabState(message.tabId);
        if (liveMonitor && state && state.isLiveUrl && state.tabId !== null && state.search) {
          liveMonitor.recordLiveTab(state.tabId, state.search.searchId, state.tabUrl);
        }
        return state;
      }
      case "LIVE_WS_STATE": {
        const senderTabId = sender && sender.tab && typeof sender.tab.id === "number" ? sender.tab.id : null;
        const tabId = typeof message.tabId === "number" ? message.tabId : senderTabId;
        if (tabId === null || !liveMonitor) return { ok: false };
        const url = typeof message.url === "string" ? message.url : (sender && sender.tab && sender.tab.url) || "";
        const observedAt = typeof message.observedAt === "number" ? message.observedAt : Date.now();
        const entry = liveMonitor.recordWsState(tabId, message.wsState, url, observedAt);
        if (entry && logger && entry.prevWsState !== entry.wsState) {
          const searchId = entry.searchId || extractTabSearchId(url) || "";
          const meta = { tabId, prevWsState: entry.prevWsState, wsState: entry.wsState };
          if (entry.wsState === "disconnected") logger.warn("live_monitor", "Live tab WebSocket disconnected", meta, searchId);
          else if (entry.wsState === "reconnecting") logger.warn("live_monitor", "Live tab WebSocket reconnecting", meta, searchId);
          else if (entry.wsState === "connected" && (entry.prevWsState === "disconnected" || entry.prevWsState === "reconnecting")) {
            logger.info("live_monitor", "Live tab WebSocket recovered", meta, searchId);
          }
        }
        return { ok: Boolean(entry), wsState: entry ? entry.wsState : "unknown" };
      }
      case "GET_LIVE_HEALTH":
        return liveMonitor ? liveMonitor.getSnapshot() : { status: "backend_offline", backendOnline: false, liveTabCount: 0, errorCount: 0, queueDepth: 0, tabs: [] };
      case "GET_LOGS":
        return { logs: logger ? logger.getLogs(message.limit) : [] };
      case "CLEAR_LOGS":
        if (logger) logger.clearLogs();
        return { ok: true };
      case "SET_TAB_AUTO_REFRESH": {
        const tabId = typeof message.tabId === "number" ? message.tabId : null;
        if (tabId === null || !liveMonitor) return { ok: false, error: "Invalid tabId." };
        if (message.enabled) liveMonitor.recordLiveTab(tabId, message.searchId || "", message.url || "");
        const updated = liveMonitor.setAutoRefresh(tabId, Boolean(message.enabled));
        if (logger) logger.info("background", `Live auto-refresh ${message.enabled ? "enabled" : "disabled"}`, { tabId }, message.searchId);
        return { ok: updated, snapshot: liveMonitor.getSnapshot() };
      }
      case "FLUSH_RETRIES": {
        const result = liveMonitor ? await liveMonitor.flushRetries() : { sent: 0, dropped: 0, deferred: 0, remaining: 0 };
        return { ok: true, ...result, snapshot: liveMonitor ? liveMonitor.getSnapshot() : null };
      }
      case "GET_BOOTSTRAP_STATUS":
        return bootstrapper ? bootstrapper.getStatus() : { status: "idle" };
      case "CANCEL_BOOTSTRAP": {
        const cancelled = bootstrapper ? bootstrapper.cancel() : false;
        return { ok: cancelled, status: bootstrapper ? bootstrapper.getStatus() : null };
      }
      case "RELOAD_TAB": {
        const tabId = typeof message.tabId === "number" ? message.tabId : null;
        if (tabId !== null && ext.tabs && typeof ext.tabs.reload === "function") {
          await ext.tabs.reload(tabId);
          return { ok: true };
        }
        return { ok: false, error: "Unable to reload tab." };
      }
      case "START_BOOTSTRAP":
        return handleStartBootstrap(message);
      case "QUEUE_ADD_CURRENT": {
        if (!gatherQueue) return { ok: false, error: "Gather queue unavailable." };
        await tabState.loadCacheFromSession();
        const sid = message.searchId || "";
        let meta = (sid && tabState.searchCache.get(sid)) || (typeof message.tabId === "number" ? tabState.tabSearches.get(message.tabId) : null);
        if (!meta && typeof message.tabId === "number") {
          const resolved = await tabState.resolveTabState(message.tabId);
          if (resolved && resolved.search) meta = resolved.search;
        }
        if (!meta || !meta.searchId) return { ok: false, error: "No active trade search found." };
        const rawQueryId = (meta.urlSearchId && meta.urlSearchId.startsWith("H4sI")) ? meta.urlSearchId : meta.searchId;
        const baseQuery = typeof decodeGzipSearchId === "function" ? await decodeGzipSearchId(rawQueryId) : null;
        const item = gatherQueue.enqueue({
          id: meta.searchId,
          searchId: meta.searchId,
          urlSearchId: meta.urlSearchId || "",
          itemName: message.itemName || meta.inferredLabel || `${meta.league || "PoE2"} - ${meta.searchId}`,
          league: meta.league || "",
          origin: meta.origin || "https://www.pathofexile.com",
          apiPrefix: meta.apiPrefix || "/api/trade2",
          searchEndpointUrl: meta.searchEndpointUrl || "",
          searchUrl: meta.searchUrl || "",
          baseQuery,
          priorExalt: message.priorExalt,
          itemCap: message.itemCap,
        });
        return { ok: Boolean(item), item, queue: gatherQueue.getSnapshot() };
      }
      case "QUEUE_GET_STATE":
        return {
          ok: true,
          queue: gatherQueue ? gatherQueue.getSnapshot() : { running: false, paused: false, items: [] },
          sweep: periodicSweep ? periodicSweep.getSnapshot() : { enabled: false, intervalMinutes: 45 },
        };
      case "QUEUE_START": {
        if (!gatherQueue) return { ok: false, error: "Gather queue unavailable." };
        const snap = gatherQueue.getSnapshot();
        const run = snap.paused ? gatherQueue.resume() : gatherQueue.start();
        run.catch(() => {});
        return { ok: true, queue: gatherQueue.getSnapshot() };
      }
      case "QUEUE_PAUSE":
        if (!gatherQueue) return { ok: false, error: "Gather queue unavailable." };
        gatherQueue.pause("user_paused");
        return { ok: true, queue: gatherQueue.getSnapshot() };
      case "QUEUE_REMOVE":
        if (!gatherQueue) return { ok: false, error: "Gather queue unavailable." };
        return { ok: gatherQueue.remove(message.id), queue: gatherQueue.getSnapshot() };
      case "QUEUE_CLEAR_DONE":
        if (!gatherQueue) return { ok: false, error: "Gather queue unavailable." };
        return { ok: true, cleared: gatherQueue.clearCompleted(), queue: gatherQueue.getSnapshot() };
      case "SWEEP_SET_CONFIG":
        if (!periodicSweep) return { ok: false, error: "Periodic sweep unavailable." };
        return {
          ok: true,
          sweep: await periodicSweep.configure({ enabled: message.enabled, intervalMinutes: message.intervalMinutes }),
        };
      default:
        return { error: `Unknown message type: ${message.type}` };
    }
  }

  streamTap.installStreamTap();
  if (ext.tabs && ext.tabs.onRemoved) {
    ext.tabs.onRemoved.addListener((tabId) => {
      tabState.tabSearches.delete(tabId);
      if (liveMonitor) liveMonitor.removeTab(tabId);
      tabState.saveCacheToSession().catch(() => {});
    });
  }
  if (ext.runtime && ext.runtime.onMessage) {
    ext.runtime.onMessage.addListener((message, sender) => handleMessage(message, sender));
  }
  if (liveMonitor) {
    const retryTimer = setInterval(() => {
      if (liveMonitor.getQueueDepth() > 0) {
        liveMonitor.flushRetries().then((r) => {
          if (logger && (r.sent > 0 || r.dropped > 0)) logger.info("background", "Flushed retry queue", r);
        }).catch(() => {});
      }
    }, 10000);
    if (retryTimer && typeof retryTimer.unref === "function") retryTimer.unref();
    liveMonitor.startAutoRefreshTimer((tab) => handleRefreshSoldIds({ tabId: tab.tabId, searchId: tab.searchId }), 60000);
  }
  if (logger) logger.loadFromStorage().catch(() => {});
  if (gatherQueue) gatherQueue.load().catch(() => {});
  if (periodicSweep) periodicSweep.load().catch(() => {});
  tabState.loadCacheFromSession().catch(() => {});
})();
