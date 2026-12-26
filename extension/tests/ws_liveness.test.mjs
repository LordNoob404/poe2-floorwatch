import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const wsObserver = require("../lib/ws_observer.js");
const logger = require("../lib/logger.js");
const liveMonitor = require("../lib/live_monitor.js");
const popupHealth = require("../lib/popup_health.js");
require("../lib/constants.js");
require("../lib/domains.js");
require("../bootstrapper.js");
const tabState = require("../lib/tab_state.js");
const streamTap = require("../lib/stream_tap.js");

function makeMockElement({ text = "", className = "", attrs = {}, inListingRow = false } = {}) {
  return {
    textContent: text,
    className,
    dataset: attrs["data-live-status"] ? { liveStatus: attrs["data-live-status"] } : {},
    getAttribute: (k) => (k in attrs ? attrs[k] : null),
    closest: (sel) => (inListingRow && (sel.includes("[data-id]") || sel.includes(".resultset")) ? {} : null),
  };
}

function makeMockDoc(selectorMap) {
  return {
    body: {},
    querySelectorAll(selector) {
      const results = [];
      for (const [key, list] of Object.entries(selectorMap)) {
        if (selector.includes(key)) results.push(...list);
      }
      return results;
    },
  };
}

test("ws_observer isLiveUrl recognizes /live on both pathofexile.com and pathofexile2.com", () => {
  assert.equal(wsObserver.isLiveUrl("https://www.pathofexile.com/trade2/search/poe2/Standard/abc123/live"), true);
  assert.equal(wsObserver.isLiveUrl("https://pathofexile2.com/trade/search/poe2/Standard/abc123/live/"), true);
  assert.equal(wsObserver.isLiveUrl({ hostname: "www.pathofexile2.com", pathname: "/trade/search/poe2/Dawn/xyz/live" }), true);
  assert.equal(wsObserver.isLiveUrl("https://www.pathofexile.com/trade2/search/poe2/Standard/abc123"), false);
  assert.equal(wsObserver.isLiveUrl("https://example.com/trade2/search/abc/live"), false);
});

test("ws_observer classifyWsStatusFromText classifies connected, reconnecting, disconnected, and unknown", () => {
  assert.equal(wsObserver.classifyWsStatusFromText("Live Search: Active"), "connected");
  assert.equal(wsObserver.classifyWsStatusFromText("Live Search: Connected"), "connected");
  assert.equal(wsObserver.classifyWsStatusFromText("Live Search: Listening..."), "connected");
  assert.equal(wsObserver.classifyWsStatusFromText("Deactivate Live Search"), "connected");
  assert.equal(wsObserver.classifyWsStatusFromText("Waiting for new items..."), "connected");

  assert.equal(wsObserver.classifyWsStatusFromText("Live Search: Reconnecting..."), "reconnecting");
  assert.equal(wsObserver.classifyWsStatusFromText("Connecting..."), "reconnecting");
  assert.equal(wsObserver.classifyWsStatusFromText("Connection interrupted"), "reconnecting");

  assert.equal(wsObserver.classifyWsStatusFromText("Live Search: Disconnected"), "disconnected");
  assert.equal(wsObserver.classifyWsStatusFromText("Connection Lost"), "disconnected");
  assert.equal(wsObserver.classifyWsStatusFromText("Activate Live Search"), "disconnected");
  assert.equal(wsObserver.classifyWsStatusFromText("Not Connected"), "disconnected");
  assert.equal(wsObserver.classifyWsStatusFromText("WebSocket closed"), "disconnected");
  assert.equal(wsObserver.classifyWsStatusFromText("Offline"), "disconnected");

  assert.equal(wsObserver.classifyWsStatusFromText(""), "unknown");
  assert.equal(wsObserver.classifyWsStatusFromText(null), "unknown");
  assert.equal(wsObserver.classifyWsStatusFromText("+82 to Maximum Life"), "unknown");
  assert.equal(wsObserver.classifyWsStatusFromText("Rate limit exceeded"), "unknown");
});

test("ws_observer inspectWsStatusFromDom handles PoE/PoE2 DOM, priority overrides, and ignores listing seller status", () => {
  // pathofexile.com/trade2: active toggle button + offline seller inside a listing row
  const docConnected = makeMockDoc({
    ".livesearch-btn": [makeMockElement({ text: "Deactivate Live Search", className: "livesearch-btn active" })],
    ".status": [makeMockElement({ text: "Offline", className: "status status-offline", inListingRow: true })],
  });
  assert.equal(wsObserver.inspectWsStatusFromDom(docConnected), "connected");

  // Alert banner overrides active button on disconnect
  const docDisconnectedBanner = makeMockDoc({
    ".livesearch-btn": [makeMockElement({ text: "Deactivate Live Search", className: "livesearch-btn active" })],
    "[role='alert']": [makeMockElement({ text: "Connection Lost - please reload" })],
  });
  assert.equal(wsObserver.inspectWsStatusFromDom(docDisconnectedBanner), "disconnected");

  // pathofexile2.com/trade: data-live-status & class fallback
  const docPoe2Reconnecting = makeMockDoc({
    "[data-live-status]": [makeMockElement({ attrs: { "data-live-status": "reconnecting" } })],
  });
  assert.equal(wsObserver.inspectWsStatusFromDom(docPoe2Reconnecting), "reconnecting");

  const docClassFallback = makeMockDoc({
    ".livesearch-btn": [makeMockElement({ text: "Live", className: "livesearch-btn disconnected" })],
  });
  assert.equal(wsObserver.inspectWsStatusFromDom(docClassFallback), "disconnected");
});

test("ws_observer createWsObserver sends on change & 60s heartbeat only, throttles mutations, and fails silently", () => {
  // Non-live tab does not attach
  assert.equal(
    wsObserver.createWsObserver({
      document: makeMockDoc({}),
      location: { hostname: "www.pathofexile.com", pathname: "/trade2/search/poe2/Standard/abc", href: "https://www.pathofexile.com/trade2/search/poe2/Standard/abc" },
    }),
    null
  );

  let clock = 10_000;
  let currentText = "Deactivate Live Search";
  const sent = [];
  let mutationCb = null;
  let pendingTimeout = null;
  let heartbeatCb = null;

  const doc = {
    body: {},
    querySelectorAll(sel) {
      if (sel.includes(".livesearch-btn")) return [makeMockElement({ text: currentText })];
      return [];
    },
  };
  class FakeMutationObserver {
    constructor(cb) { mutationCb = cb; }
    observe() {}
    disconnect() { mutationCb = null; }
  }

  const obs = wsObserver.createWsObserver({
    document: doc,
    location: {
      hostname: "www.pathofexile2.com",
      pathname: "/trade/search/poe2/Standard/xyz/live",
      href: "https://www.pathofexile2.com/trade/search/poe2/Standard/xyz/live",
    },
    runtime: {
      sendMessage: (msg) => { sent.push(msg); return Promise.resolve(); },
    },
    MutationObserver: FakeMutationObserver,
    now: () => clock,
    setTimeout: (fn, ms) => { pendingTimeout = { fn, ms }; return 1; },
    clearTimeout: () => { pendingTimeout = null; },
    setInterval: (fn) => { heartbeatCb = fn; return 2; },
    clearInterval: () => { heartbeatCb = null; },
  });

  // Initial check sends connected
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0], {
    type: "LIVE_WS_STATE",
    wsState: "connected",
    url: "https://www.pathofexile2.com/trade/search/poe2/Standard/xyz/live",
    observedAt: 10_000,
  });

  // Burst of mutations with no state change: throttled to 1 check, sends 0 messages
  clock += 100;
  mutationCb();
  mutationCb();
  assert.equal(pendingTimeout.ms, 500);
  clock += 500;
  pendingTimeout.fn();
  assert.equal(sent.length, 1);

  // State changes to disconnected -> sends immediately after throttle
  currentText = "Activate Live Search";
  mutationCb();
  clock += 500;
  pendingTimeout.fn();
  assert.equal(sent.length, 2);
  assert.equal(sent[1].wsState, "disconnected");

  // Heartbeat before 60s does not resend; after 60s resends heartbeat
  clock += 30_000;
  heartbeatCb();
  assert.equal(sent.length, 2);
  clock += 35_000;
  heartbeatCb();
  assert.equal(sent.length, 3);
  assert.equal(sent[2].wsState, "disconnected");
  obs.stop();

  // Missing or throwing runtime fails silently
  const silentObs = wsObserver.createWsObserver({
    document: doc,
    location: { hostname: "www.pathofexile.com", pathname: "/trade2/search/poe2/Test/q1/live", href: "https://www.pathofexile.com/trade2/search/poe2/Test/q1/live" },
    runtime: { sendMessage: () => { throw new Error("runtime gone"); } },
    MutationObserver: null,
    setInterval: () => 9,
    clearInterval: () => {},
  });
  assert.ok(silentObs);
  silentObs.stop();
});

test("live_monitor surfaces WS disconnected/reconnecting immediately, recovers, and preserves unknown hit-gap logic", () => {
  liveMonitor.resetForTests();
  const t0 = 1_000_000;
  const liveUrl = "https://www.pathofexile.com/trade2/search/poe2/Test/ws1/live";
  liveMonitor.recordLiveTab(10, "ws1", liveUrl, t0);
  liveMonitor.recordCapture(10, "ws1", 3, liveUrl, t0);
  assert.equal(liveMonitor.getSnapshot(t0 + 1000).status, "connected");

  // Immediate transition to reconnecting within 2 seconds (no 45m wait!)
  liveMonitor.recordWsState(10, "reconnecting", liveUrl, t0 + 2000);
  let snap = liveMonitor.getSnapshot(t0 + 2500);
  assert.equal(snap.status, "reconnecting");
  assert.equal(snap.tabs[0].status, "reconnecting");
  assert.equal(snap.tabs[0].wsState, "reconnecting");
  assert.equal(snap.tabs[0].wsUpdatedAt, t0 + 2000);

  // Immediate transition to disconnected
  liveMonitor.recordWsState(10, "disconnected", liveUrl, t0 + 3000);
  snap = liveMonitor.getSnapshot(t0 + 3500);
  assert.equal(snap.status, "disconnected");
  assert.equal(snap.tabs[0].status, "disconnected");
  assert.equal(snap.tabs[0].wsState, "disconnected");

  // Recovery back to connected
  liveMonitor.recordWsState(10, "connected", liveUrl, t0 + 4000);
  snap = liveMonitor.getSnapshot(t0 + 4500);
  assert.equal(snap.status, "connected");
  assert.equal(snap.tabs[0].status, "connected");
  assert.equal(snap.tabs[0].wsState, "connected");

  // Preserves existing idle/stale hit-gap logic when wsState is unknown
  liveMonitor.recordLiveTab(11, "ws2", "https://www.pathofexile2.com/trade/search/poe2/Test/ws2/live", t0);
  liveMonitor.recordCapture(11, "ws2", 1, undefined, t0);
  liveMonitor.recordWsState(11, "unknown", undefined, t0 + 5000);
  assert.equal(liveMonitor.getSnapshot(t0 + 15 * 60 * 1000 + 1).tabs.find((t) => t.tabId === 11).status, "idle");
  assert.equal(liveMonitor.getSnapshot(t0 + 45 * 60 * 1000 + 1).tabs.find((t) => t.tabId === 11).status, "stale");
  liveMonitor.resetForTests();
});

test("popup_health formatWsBadge and renderSnapshot render WS badges on tracked /live tabs", () => {
  assert.deepEqual(popupHealth.formatWsBadge("connected"), { label: "WS Live", cls: "lh-ws-connected" });
  assert.deepEqual(popupHealth.formatWsBadge("reconnecting"), { label: "WS Reconnecting", cls: "lh-ws-reconnecting" });
  assert.deepEqual(popupHealth.formatWsBadge("disconnected"), { label: "WS Disconnected", cls: "lh-ws-disconnected" });
  assert.equal(popupHealth.formatWsBadge("unknown"), null);
  assert.equal(popupHealth.formatWsBadge(undefined), null);
  assert.equal(popupHealth.STATUS_LABELS.reconnecting, "Reconnecting");
  assert.equal(popupHealth.STATUS_LABELS.disconnected, "Disconnected");

  const makeNode = (tag) => ({
    tag, id: "", className: "", textContent: "", title: "", style: {}, children: [], parentNode: null,
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    insertBefore(c, ref) { c.parentNode = this; const idx = this.children.indexOf(ref); if (idx >= 0) this.children.splice(idx, 0, c); else this.children.push(c); return c; },
  });
  const card = makeNode("div");
  const pill = makeNode("span");
  const logs = makeNode("div");
  const head = makeNode("head");
  card.appendChild(logs);
  const byId = { "lh-status-pill": pill, "lh-logs": logs };
  const prevDoc = globalThis.document;
  const prevSetInterval = globalThis.setInterval;
  const prevClearInterval = globalThis.clearInterval;
  globalThis.setInterval = () => 1;
  globalThis.clearInterval = () => {};
  globalThis.document = {
    head,
    getElementById: (id) => byId[id] || null,
    createElement: (tag) => makeNode(tag),
  };
  try {
    const ctrl = popupHealth.createController();
    ctrl.renderSnapshot({
      status: "disconnected",
      backendOnline: true,
      queueDepth: 0,
      errorCount: 0,
      lastCaptureAgeMs: 5000,
      tabs: [
        { tabId: 1, searchId: "abc123", url: "https://www.pathofexile.com/trade2/search/poe2/Test/abc123/live", wsState: "disconnected", lastCaptureAgeMs: 5000 },
        { tabId: 2, searchId: "def456", url: "https://www.pathofexile2.com/trade/search/poe2/Test/def456/live", wsState: "connected", lastCaptureAgeMs: 1000 },
        { tabId: 3, searchId: "ghi789", url: "", wsState: "unknown", lastCaptureAgeMs: null },
      ],
    });
    assert.equal(pill.textContent, "Disconnected");
    assert.equal(pill.className, "lh-pill lh-disconnected");
    const tabsEl = card.children.find((c) => c.id === "lh-tabs");
    assert.ok(tabsEl);
    assert.equal(tabsEl.children.length, 3);
    assert.equal(tabsEl.children[0].children[1].textContent, "WS Disconnected");
    assert.equal(tabsEl.children[1].children[1].textContent, "WS Live");
    assert.equal(tabsEl.children[2].children.length, 1);
  } finally {
    globalThis.document = prevDoc;
    globalThis.setInterval = prevSetInterval;
    globalThis.clearInterval = prevClearInterval;
  }
});

test("stream_tap generateBatchId and extractRateLimitHeaderSnapshot sanitize and omit secrets", () => {
  const deterministic = streamTap.generateBatchId(1_700_000_000_000, () => 0.5);
  assert.match(deterministic, /^b_[0-9a-z]+_[0-9a-z]{4}$/);
  assert.equal(deterministic, streamTap.generateBatchId(1_700_000_000_000, () => 0.5));
  const randomId = streamTap.generateBatchId();
  assert.match(randomId, /^b_[0-9a-z]+_[0-9a-z]{4}$/);

  // Headers instance with secrets mixed in
  const hdrs = new Headers({
    "X-Rate-Limit-Ip-State": "5:10:0,12:60:0",
    "X-Rate-Limit-Account-State": "3:10:60",
    "Retry-After": "60",
    "Set-Cookie": "POESESSID=secret123",
    Authorization: "Bearer super-secret",
  });
  const snap1 = streamTap.extractRateLimitHeaderSnapshot(hdrs);
  assert.deepEqual(snap1, {
    "X-Rate-Limit-Ip-State": "5:10:0,12:60:0",
    "X-Rate-Limit-Account-State": "3:10:60",
    "Retry-After": "60",
  });
  assert.equal("Set-Cookie" in snap1, false);
  assert.equal("Authorization" in snap1, false);

  // WebRequest responseHeaders array (case-insensitive)
  const snap2 = streamTap.extractRateLimitHeaderSnapshot([
    { name: "x-rate-limit-ip-state", value: "10:10:30" },
    { name: "cookie", value: "POESESSID=leakme" },
    { name: "retry-after", value: "30\r\nInjected: bad" },
  ]);
  assert.equal(snap2["X-Rate-Limit-Ip-State"], "10:10:30");
  assert.equal(snap2["Retry-After"], "30 Injected: bad");
  assert.equal("cookie" in snap2, false);

  // Plain object
  const snap3 = streamTap.extractRateLimitHeaderSnapshot({ "X-Rate-Limit-Account-State": "1:5:0", Cookie: "a=b" });
  assert.deepEqual(snap3, { "X-Rate-Limit-Account-State": "1:5:0" });
});

test("stream_tap logs batchId across live-hit/passive-ingest/retries and rate-limit snapshots on 429", async () => {
  logger.resetForTests();
  liveMonitor.resetForTests();
  tabState.searchCache.clear();
  tabState.tabSearches.clear();
  const prevFetch = globalThis.fetch;
  const prevSafeGetTab = tabState.safeGetTab;
  const prevSaveCache = tabState.saveCacheToSession;
  const prevBadge = tabState.updateUnbootstrappedBadge;
  tabState.safeGetTab = async () => ({ id: 55, url: "https://www.pathofexile.com/trade2/search/poe2/Test/corr1/live" });
  tabState.saveCacheToSession = async () => {};
  tabState.updateUnbootstrappedBadge = () => {};

  try {
    // 1. Live-hit 500 logs batchId + rateLimit headers and propagates batchId into retry queue
    globalThis.fetch = async (url) => {
      if (url.includes("/api/watchlists/corr1/live-hit")) {
        return {
          ok: false,
          status: 500,
          headers: new Headers({ "Retry-After": "12", "Set-Cookie": "POESESSID=nope" }),
        };
      }
      return { ok: true, status: 200 };
    };
    await streamTap.handleFetchResponse(
      { tabId: 55, url: "https://www.pathofexile.com/api/trade2/fetch/id1?query=corr1" },
      { result: [{ id: "id1", item: { name: "Test Amulet" } }] }
    );
    const errLog = logger.getLogs().find((l) => l.message.includes("HTTP 500"));
    assert.ok(errLog);
    assert.match(errLog.meta.batchId, /^b_[0-9a-z]+_[0-9a-z]{4}$/);
    assert.deepEqual(errLog.meta.rateLimit, { "Retry-After": "12" });
    assert.equal(JSON.stringify(errLog).includes("nope"), false);

    // Retry flush drop preserves same batchId
    await liveMonitor.flushRetries(async () => ({ ok: false, status: 400 }), Date.now());
    const dropLog = logger.getLogs().find((l) => l.message.includes("Dropped retry item"));
    assert.ok(dropLog);
    assert.equal(dropLog.meta.batchId, errLog.meta.batchId);

    // 2. Trade API 429 response headers logged with sanitized rate-limit snapshot only
    streamTap.logTradeResponseError({
      statusCode: 429,
      responseHeaders: [
        { name: "X-Rate-Limit-Ip-State", value: "16:10:60" },
        { name: "Retry-After", value: "60" },
        { name: "Set-Cookie", value: "POESESSID=secretval" },
      ],
    });
    const rlLog = logger.getLogs().find((l) => l.message.includes("Trade API HTTP 429"));
    assert.ok(rlLog);
    assert.equal(rlLog.level, "warn");
    assert.deepEqual(rlLog.meta.rateLimit, { "X-Rate-Limit-Ip-State": "16:10:60", "Retry-After": "60" });
    assert.equal(JSON.stringify(rlLog).includes("secretval"), false);
  } finally {
    globalThis.fetch = prevFetch;
    tabState.safeGetTab = prevSafeGetTab;
    tabState.saveCacheToSession = prevSaveCache;
    tabState.updateUnbootstrappedBadge = prevBadge;
    tabState.searchCache.clear();
    tabState.tabSearches.clear();
    liveMonitor.resetForTests();
    logger.resetForTests();
  }
});
