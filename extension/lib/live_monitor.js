(function (root) {
  "use strict";

  const MAX_QUEUE = 100;
  const IDLE_MS = 15 * 60 * 1000;
  const STALE_MS = 45 * 60 * 1000;
  const AUTO_REFRESH_INTERVAL_MS = 12 * 60 * 1000;
  const AUTO_REFRESH_CHECK_MS = 60 * 1000;
  const BACKOFF_MS = [2000, 5000, 15000, 30000];
  const DROP_STATUSES = new Set([400, 404, 422]);
  const VALID_WS_STATES = new Set(["connected", "reconnecting", "disconnected", "unknown"]);
  const STATUS_RANK = { connected: 0, idle: 1, reconnecting: 2, stale: 3, disconnected: 4, error: 5, backend_offline: 6 };
  const normalizeWsState = (s) => (typeof s === "string" && VALID_WS_STATES.has(s) ? s : "unknown");

  const tabs = new Map();
  let queue = [];
  let backendOnline = true;
  let errorCount = 0;
  let flushing = false;
  let autoRefreshTimer = null;
  let nextSeqId = 1;

  const log = (level, msg, meta, searchId) => {
    const l = root.FloorWatchLogger;
    if (l && typeof l[level] === "function") l[level]("live_monitor", msg, meta, searchId);
  };
  const nowOr = (ms) => (typeof ms === "number" ? ms : Date.now());

  function ensureTab(tabId, searchId, url, nowMs) {
    const now = nowOr(nowMs);
    let e = tabs.get(tabId);
    if (!e) {
      e = {
        tabId, searchId: searchId || "", url: url || "", openedAt: now, lastCaptureAt: null, hitsCount: 0,
        lastError: null, lastErrorAt: null, lastStatusCode: null, autoRefresh: false, autoRefreshPausedReason: null, lastRefreshAt: now,
        wsState: "unknown", prevWsState: "unknown", wsUpdatedAt: null,
      };
      tabs.set(tabId, e);
    } else {
      if (searchId) e.searchId = searchId;
      if (url) e.url = url;
    }
    return e;
  }

  function recordLiveTab(tabId, searchId, url, nowMs) {
    return typeof tabId === "number" && tabId >= 0 ? ensureTab(tabId, searchId, url, nowMs) : null;
  }

  function recordWsState(tabId, wsState, url, nowMs) {
    if (typeof tabId !== "number" || tabId < 0) return null;
    const now = nowOr(nowMs);
    const d = root.FloorWatchDomains;
    const inferredId = url && d && typeof d.extractTabSearchId === "function" ? d.extractTabSearchId(url) : "";
    const e = ensureTab(tabId, inferredId, url || "", now);
    e.prevWsState = e.wsState;
    e.wsState = normalizeWsState(wsState);
    e.wsUpdatedAt = now;
    return e;
  }

  function recordCapture(tabId, searchId, itemCount, url, nowMs) {
    if (typeof tabId !== "number" || tabId < 0) return null;
    const e = ensureTab(tabId, searchId, url, nowOr(nowMs));
    e.lastCaptureAt = nowOr(nowMs);
    e.hitsCount += typeof itemCount === "number" && itemCount > 0 ? itemCount : 0;
    e.lastError = null;
    e.lastErrorAt = null;
    e.lastStatusCode = 200;
    return e;
  }

  function recordError(tabId, searchId, errMsg, statusCode, nowMs) {
    const now = nowOr(nowMs);
    errorCount += 1;
    if (typeof tabId !== "number" || tabId < 0) return null;
    const e = ensureTab(tabId, searchId, "", now);
    e.lastError = errMsg ? String(errMsg).slice(0, 300) : "Unknown error";
    e.lastErrorAt = now;
    e.lastStatusCode = typeof statusCode === "number" ? statusCode : null;
    return e;
  }

  const removeTab = (tabId) => tabs.delete(tabId);
  const setBackendOnline = (ok) => { backendOnline = Boolean(ok); };
  const getQueueDepth = () => queue.length;

  function setAutoRefresh(tabId, enabled, nowMs) {
    const e = tabs.get(tabId);
    if (!e) return false;
    e.autoRefresh = Boolean(enabled);
    if (enabled) { e.autoRefreshPausedReason = null; e.lastRefreshAt = nowOr(nowMs); }
    return true;
  }

  function pauseAutoRefresh(tabId, reason) {
    const e = tabs.get(tabId);
    if (!e) return false;
    e.autoRefresh = false;
    e.autoRefreshPausedReason = reason || "paused";
    return true;
  }

  function computeTabStatus(e, now) {
    if (!backendOnline) return "backend_offline";
    if (e.lastError && (e.lastCaptureAt === null || (e.lastErrorAt !== null && e.lastErrorAt >= e.lastCaptureAt))) return "error";
    if (e.wsState === "disconnected") return "disconnected";
    if (e.wsState === "reconnecting") return "reconnecting";
    if (e.lastCaptureAt !== null) {
      const age = now - e.lastCaptureAt;
      if (age > STALE_MS) return "stale";
      if (age > IDLE_MS) return "idle";
    }
    return "connected";
  }

  function enqueueRetry(item, nowMs) {
    if (!item || !item.url) return queue.length;
    const now = nowOr(nowMs);
    if (queue.length >= MAX_QUEUE) queue.shift();
    queue.push({
      id: nextSeqId++, searchId: item.searchId || "", url: item.url,
      body: typeof item.body === "string" ? item.body : JSON.stringify(item.body || {}),
      tabId: typeof item.tabId === "number" ? item.tabId : null, source: item.source || "live",
      batchId: item.batchId || null,
      attempts: 0, nextAttemptAt: now, enqueuedAt: now,
    });
    return queue.length;
  }

  function scheduleBackoff(item, now) {
    item.nextAttemptAt = now + BACKOFF_MS[Math.min(item.attempts, BACKOFF_MS.length - 1)];
    item.attempts += 1;
  }

  async function flushRetries(fetchFn, nowMs) {
    if (flushing || queue.length === 0) return { sent: 0, dropped: 0, deferred: 0, remaining: queue.length };
    const fetchImpl = typeof fetchFn === "function" ? fetchFn : typeof root.fetch === "function" ? root.fetch : null;
    if (!fetchImpl) return { sent: 0, dropped: 0, deferred: queue.length, remaining: queue.length };
    flushing = true;
    const now = nowOr(nowMs);
    let sent = 0, dropped = 0, deferred = 0, networkFailed = false;
    const nextQueue = [];
    try {
      for (const item of queue) {
        if (networkFailed || item.nextAttemptAt > now) { nextQueue.push(item); deferred += 1; continue; }
        const controller = typeof AbortController === "function" ? new AbortController() : null;
        const timer = controller ? setTimeout(() => controller.abort(), 4000) : null;
        try {
          const opts = { method: "POST", headers: { "Content-Type": "application/json" }, body: item.body };
          if (controller) opts.signal = controller.signal;
          const resp = await fetchImpl(item.url, opts);
          const status = resp && typeof resp.status === "number" ? resp.status : 0;
          if (resp && resp.ok) { backendOnline = true; sent += 1; }
          else if (DROP_STATUSES.has(status) || (status > 0 && status < 500)) {
            backendOnline = true; dropped += 1;
            log("warn", `Dropped retry item after HTTP ${status}`, { status, url: item.url, batchId: item.batchId }, item.searchId);
          } else {
            if (status === 0) backendOnline = false;
            scheduleBackoff(item, now); nextQueue.push(item); deferred += 1;
          }
        } catch (err) {
          backendOnline = false; networkFailed = true;
          scheduleBackoff(item, now); nextQueue.push(item); deferred += 1;
          log("warn", "Retry flush backend unreachable", { error: err instanceof Error ? err.message : String(err), batchId: item.batchId }, item.searchId);
        } finally {
          if (timer !== null) clearTimeout(timer);
        }
      }
      queue = nextQueue;
      return { sent, dropped, deferred, remaining: queue.length };
    } finally {
      flushing = false;
    }
  }

  const isRateLimit = (r) => Boolean(r && (r.rateLimited === true || r.status === 429 || r.statusCode === 429 || r.penalty === true || r.reason === "rate_limited_429" || r.reason === "active_penalty"));

  async function checkAutoRefresh(refreshFn, nowMs) {
    if (typeof refreshFn !== "function") return 0;
    const now = nowOr(nowMs);
    let refreshed = 0;
    for (const e of tabs.values()) {
      if (!e.autoRefresh || e.autoRefreshPausedReason || now - (e.lastRefreshAt || 0) < AUTO_REFRESH_INTERVAL_MS) continue;
      e.lastRefreshAt = now;
      refreshed += 1;
      try {
        const res = await refreshFn({ ...e });
        if (isRateLimit(res)) {
          pauseAutoRefresh(e.tabId, "rate_limited_429");
          recordError(e.tabId, e.searchId, "Auto-refresh hard-paused on HTTP 429", 429, now);
          log("warn", "Auto-refresh hard-paused (429)", { tabId: e.tabId }, e.searchId);
        } else if (res && res.ok === false) {
          log("warn", "Auto-refresh failed", { tabId: e.tabId, error: res.error || "unknown" }, e.searchId);
        }
      } catch (err) {
        log("warn", "Auto-refresh threw error", { tabId: e.tabId, error: err instanceof Error ? err.message : String(err) }, e.searchId);
      }
    }
    return refreshed;
  }

  function stopAutoRefreshTimer() {
    if (autoRefreshTimer !== null) { clearInterval(autoRefreshTimer); autoRefreshTimer = null; }
  }

  function startAutoRefreshTimer(refreshFn, checkIntervalMs) {
    stopAutoRefreshTimer();
    const interval = typeof checkIntervalMs === "number" && checkIntervalMs > 0 ? checkIntervalMs : AUTO_REFRESH_CHECK_MS;
    autoRefreshTimer = setInterval(() => { checkAutoRefresh(refreshFn).catch(() => {}); }, interval);
    if (autoRefreshTimer && typeof autoRefreshTimer.unref === "function") autoRefreshTimer.unref();
    return autoRefreshTimer;
  }

  function getSnapshot(nowMs) {
    const now = nowOr(nowMs);
    let overall = backendOnline ? "connected" : "backend_offline";
    let maxLastCaptureAt = null;
    const tabList = [];
    for (const e of tabs.values()) {
      const status = computeTabStatus(e, now);
      if (STATUS_RANK[status] > STATUS_RANK[overall]) overall = status;
      if (e.lastCaptureAt !== null && (maxLastCaptureAt === null || e.lastCaptureAt > maxLastCaptureAt)) maxLastCaptureAt = e.lastCaptureAt;
      tabList.push({
        tabId: e.tabId, searchId: e.searchId, url: e.url, status, wsState: e.wsState, wsUpdatedAt: e.wsUpdatedAt,
        lastCaptureAt: e.lastCaptureAt,
        lastCaptureAgeMs: e.lastCaptureAt !== null ? Math.max(0, now - e.lastCaptureAt) : null, hitsCount: e.hitsCount,
        lastError: e.lastError, lastStatusCode: e.lastStatusCode, autoRefresh: e.autoRefresh,
        autoRefreshPausedReason: e.autoRefreshPausedReason, lastRefreshAt: e.lastRefreshAt,
      });
    }
    return {
      status: overall, backendOnline, liveTabCount: tabList.length, errorCount, queueDepth: queue.length, maxQueue: MAX_QUEUE,
      lastCaptureAt: maxLastCaptureAt, lastCaptureAgeMs: maxLastCaptureAt !== null ? Math.max(0, now - maxLastCaptureAt) : null, tabs: tabList,
    };
  }

  function resetForTests() {
    stopAutoRefreshTimer(); tabs.clear(); queue = []; backendOnline = true; errorCount = 0; flushing = false; nextSeqId = 1;
  }

  const api = {
    MAX_QUEUE, IDLE_MS, STALE_MS, AUTO_REFRESH_INTERVAL_MS, BACKOFF_MS,
    recordLiveTab, recordWsState, recordCapture, recordError, removeTab, enqueueRetry, flushRetries, getQueueDepth,
    setBackendOnline, setAutoRefresh, pauseAutoRefresh, checkAutoRefresh, startAutoRefreshTimer, stopAutoRefreshTimer,
    getSnapshot, resetForTests,
  };
  root.FloorWatchLiveMonitor = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
