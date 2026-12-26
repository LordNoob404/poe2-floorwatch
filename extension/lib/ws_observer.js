(function (root) {
  "use strict";

  const THROTTLE_MS = 500;
  const HEARTBEAT_MS = 60 * 1000;
  const POE_HOST_RE = /(?:^|\.)pathofexile2?\.com$/i;
  const LIVE_CTRL_SEL = ".livesearch-btn, [class*='livesearch'], [class*='live-search'], .live-status, [data-live-status]";
  const STATUS_SEL = ".status, .error-banner, .offline-banner, .alert-danger, .alert-warning, [role='alert']";
  const PRIORITY = { unknown: 0, connected: 1, reconnecting: 2, disconnected: 3 };

  const RECONNECTING_RE = /\breconnecting\b|\bconnecting(?:\s*\.{2,}|\s*…|\s+to\b)|^\s*connecting\s*$|\bconnection\s+interrupted\b|\bretrying\s+(?:live\s*search|connection)\b/i;
  const DISCONNECTED_RE = /\bdisconnected\b|\bnot\s+connected\b|\bconnection\s+(?:lost|closed|failed|error|dropped)\b|\b(?:web)?socket\s+(?:closed|error|disconnected|failed)\b|\blive\s*search\b[^.!?\n]{0,30}\b(?:disconnected|inactive|stopped|paused|offline|error|failed|lost)\b|\bactivate\s+live\s*search\b|\b(?:unable\s+to\s+connect|error\s+connecting)\b|^\s*offline\s*$/i;
  const CONNECTED_RE = /\bdeactivate\s+live\s*search\b|\blive\s*search\b[^.!?\n]{0,30}\b(?:active|connected|listening|running|enabled|online)\b|\bwaiting\s+for\s+(?:new\s+)?(?:items|listings|results)\b|\b(?:connected|listening)\b/i;

  function isLiveUrl(urlOrLoc) {
    if (!urlOrLoc) return false;
    if (typeof urlOrLoc === "string") {
      try {
        const u = new URL(urlOrLoc);
        return POE_HOST_RE.test(u.hostname) && u.pathname.replace(/\/+$/, "").endsWith("/live");
      } catch (_) { return false; }
    }
    const path = typeof urlOrLoc.pathname === "string" ? urlOrLoc.pathname : "";
    const host = typeof urlOrLoc.hostname === "string" ? urlOrLoc.hostname : "";
    return (!host || POE_HOST_RE.test(host)) && path.replace(/\/+$/, "").endsWith("/live");
  }

  function classifyWsStatusFromText(rawText) {
    if (typeof rawText !== "string") return "unknown";
    const text = rawText.replace(/\s+/g, " ").trim();
    if (!text) return "unknown";
    if (RECONNECTING_RE.test(text)) return "reconnecting";
    if (DISCONNECTED_RE.test(text)) return "disconnected";
    if (CONNECTED_RE.test(text)) return "connected";
    return "unknown";
  }

  function classifyWsStatusFromClasses(className, isLiveControl) {
    if (typeof className !== "string" || !className.trim()) return "unknown";
    const t = new Set(className.toLowerCase().split(/\s+/).filter(Boolean));
    if (t.has("disconnected") || t.has("ws-disconnected") || t.has("connection-lost")) return "disconnected";
    if (t.has("reconnecting") || t.has("ws-reconnecting")) return "reconnecting";
    if (isLiveControl) {
      if (t.has("error") || t.has("offline") || t.has("inactive")) return "disconnected";
      if (t.has("connecting")) return "reconnecting";
      if (t.has("connected") || t.has("active") || t.has("listening")) return "connected";
    }
    return "unknown";
  }

  const readAttr = (el, k) => (el && typeof el.getAttribute === "function" ? el.getAttribute(k) || "" : "");
  const inListingRow = (el) => Boolean(el && typeof el.closest === "function" && el.closest("[data-id], .resultset"));

  function classifyElement(el, isLiveControl) {
    if (!el) return "unknown";
    const dataAttr = readAttr(el, "data-live-status") || (el.dataset && el.dataset.liveStatus) || "";
    const candidates = [dataAttr, el.textContent, readAttr(el, "aria-label"), readAttr(el, "title")];
    for (const c of candidates) {
      const state = classifyWsStatusFromText(typeof c === "string" ? c : "");
      if (state !== "unknown") return state;
    }
    return classifyWsStatusFromClasses(typeof el.className === "string" ? el.className : "", isLiveControl);
  }

  function inspectWsStatusFromDom(doc) {
    const targetDoc = doc || (typeof document !== "undefined" ? document : null);
    if (!targetDoc || typeof targetDoc.querySelectorAll !== "function") return "unknown";
    const seen = new Set();
    let best = "unknown";
    const scan = (sel, isLiveControl) => {
      let nodes;
      try { nodes = targetDoc.querySelectorAll(sel); } catch (_) { return; }
      for (const el of nodes || []) {
        if (!el || seen.has(el) || (!isLiveControl && inListingRow(el))) continue;
        seen.add(el);
        const state = classifyElement(el, isLiveControl);
        if (PRIORITY[state] > PRIORITY[best]) best = state;
      }
    };
    scan(LIVE_CTRL_SEL, true);
    scan(STATUS_SEL, false);
    return best;
  }

  function sendStateSafe(runtime, payload) {
    if (!runtime || typeof runtime.sendMessage !== "function") return false;
    try {
      const res = runtime.sendMessage(payload);
      if (res && typeof res.catch === "function") res.catch(() => {});
      return true;
    } catch (_) { return false; }
  }

  function createWsObserver(opts) {
    const o = opts || {};
    const doc = o.document || (typeof document !== "undefined" ? document : null);
    const loc = o.location || (typeof location !== "undefined" ? location : null);
    if (!doc || !isLiveUrl(loc)) return null;
    const ext = typeof browser !== "undefined" ? browser : typeof chrome !== "undefined" ? chrome : null;
    const runtime = "runtime" in o ? o.runtime : ext && ext.runtime ? ext.runtime : null;
    const ObserverCtor = "MutationObserver" in o ? o.MutationObserver : typeof MutationObserver === "function" ? MutationObserver : null;
    const nowFn = typeof o.now === "function" ? o.now : Date.now;
    const setTimer = typeof o.setTimeout === "function" ? o.setTimeout : setTimeout;
    const clearTimer = typeof o.clearTimeout === "function" ? o.clearTimeout : clearTimeout;
    const setInt = typeof o.setInterval === "function" ? o.setInterval : setInterval;
    const clearInt = typeof o.clearInterval === "function" ? o.clearInterval : clearInterval;
    const throttleMs = typeof o.throttleMs === "number" && o.throttleMs >= 0 ? o.throttleMs : THROTTLE_MS;
    const heartbeatMs = typeof o.heartbeatMs === "number" && o.heartbeatMs > 0 ? o.heartbeatMs : HEARTBEAT_MS;

    let lastSentState = null;
    let lastSentAt = -Infinity;
    let throttleTimer = null;
    let heartbeatTimer = null;
    let observer = null;
    let stopped = false;

    function checkAndReport(isHeartbeat) {
      if (stopped) return "unknown";
      const wsState = inspectWsStatusFromDom(doc);
      const nowMs = nowFn();
      if (wsState !== lastSentState || (isHeartbeat && lastSentState !== null && nowMs - lastSentAt >= heartbeatMs)) {
        lastSentState = wsState;
        lastSentAt = nowMs;
        sendStateSafe(runtime, { type: "LIVE_WS_STATE", wsState, url: (loc && loc.href) || "", observedAt: nowMs });
      }
      return wsState;
    }

    function scheduleCheck() {
      if (stopped || throttleTimer !== null) return;
      throttleTimer = setTimer(() => { throttleTimer = null; checkAndReport(false); }, throttleMs);
    }

    checkAndReport(false);
    const target = doc.body || doc.documentElement;
    if (ObserverCtor && target) {
      observer = new ObserverCtor(() => scheduleCheck());
      observer.observe(target, {
        childList: true, subtree: true, characterData: true, attributes: true,
        attributeFilter: ["class", "data-live-status", "aria-label", "title"],
      });
    }
    heartbeatTimer = setInt(() => checkAndReport(true), heartbeatMs);
    if (heartbeatTimer && typeof heartbeatTimer.unref === "function") heartbeatTimer.unref();

    return {
      checkNow: () => checkAndReport(false),
      getLastState: () => lastSentState,
      stop() {
        stopped = true;
        if (observer) { observer.disconnect(); observer = null; }
        if (throttleTimer !== null) { clearTimer(throttleTimer); throttleTimer = null; }
        if (heartbeatTimer !== null) { clearInt(heartbeatTimer); heartbeatTimer = null; }
      },
    };
  }

  const api = {
    THROTTLE_MS, HEARTBEAT_MS, isLiveUrl, classifyWsStatusFromText,
    classifyWsStatusFromClasses, inspectWsStatusFromDom, createWsObserver,
  };
  root.FloorWatchWsObserver = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else if (!root.__floorwatchWsObserverLoaded && typeof document !== "undefined" && typeof location !== "undefined") {
    root.__floorwatchWsObserverLoaded = true;
    createWsObserver();
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
