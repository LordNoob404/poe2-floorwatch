import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const logger = require("../lib/logger.js");
const liveMonitor = require("../lib/live_monitor.js");
require("../lib/constants.js");
require("../lib/domains.js");
require("../bootstrapper.js");
const tabState = require("../lib/tab_state.js");
const searchClient = require("../lib/search_client.js");
const streamTap = require("../lib/stream_tap.js");

test("logger scrubs tokens, cookies, auth headers, account keys, and #1234 discriminators", () => {
  logger.resetForTests();

  const raw =
    'hideout_token=abc123 whisper_token="wt_99" POESESSID=deadbeef Cookie: a=1; b=2 ' +
    "Authorization: Bearer eyJhbGciOi.payload.sig JWT header.body.sig seller=Exile#1234";
  const scrubbed = logger.scrubText(raw);
  assert.equal(scrubbed.includes("abc123"), false);
  assert.equal(scrubbed.includes("wt_99"), false);
  assert.equal(scrubbed.includes("deadbeef"), false);
  assert.equal(scrubbed.includes("a=1"), false);
  assert.equal(scrubbed.includes("b=2"), false);
  assert.equal(scrubbed.includes("eyJhbGciOi"), false);
  assert.equal(scrubbed.includes("header.body.sig"), false);
  assert.equal(scrubbed.includes("#1234"), false);
  assert.equal(scrubbed.includes("[REDACTED]"), true);

  const meta = logger.scrubMeta({
    hideout_token: "secret-hideout",
    whisper_token: "secret-whisper",
    POESESSID: "sess-1",
    cookie: "sid=999",
    authorization: "Bearer secret",
    account: "PlayerOne#4321",
    account_name: "PlayerTwo#5678",
    nested: { sellerAccount: "PlayerThree#9012", note: "ping Foo#0007" },
    itemCount: 10,
  });
  assert.equal(meta.hideout_token, "[REDACTED]");
  assert.equal(meta.whisper_token, "[REDACTED]");
  assert.equal(meta.POESESSID, "[REDACTED]");
  assert.equal(meta.cookie, "[REDACTED]");
  assert.equal(meta.authorization, "[REDACTED]");
  assert.equal(meta.account, "[REDACTED]");
  assert.equal(meta.account_name, "[REDACTED]");
  assert.equal(meta.nested.sellerAccount, "[REDACTED]");
  assert.equal(meta.nested.note, "ping Foo#[REDACTED]");
  assert.equal(meta.itemCount, 10);

  const entry = logger.info("test", "user Bob#1234 whisper_token=xyz", { account: "Bob#1234", count: 3 }, "s1");
  assert.equal(entry.message.includes("#1234"), false);
  assert.equal(entry.message.includes("xyz"), false);
  assert.equal(entry.meta.account, "[REDACTED]");
  assert.equal(entry.meta.count, 3);
  logger.resetForTests();
});

test("logger enforces MAX_LOGS=200 ring buffer and persists best-effort", async () => {
  logger.resetForTests();
  const prevBrowser = globalThis.browser;
  const prevFetch = globalThis.fetch;
  let stored = null;
  globalThis.browser = {
    storage: {
      local: {
        set: async (obj) => { stored = obj[logger.STORAGE_KEY]; },
        get: async () => ({ [logger.STORAGE_KEY]: stored || [] }),
      },
    },
  };
  globalThis.fetch = async () => ({ ok: true, status: 200 });

  try {
    for (let i = 0; i < 250; i += 1) {
      logger.info("ring", `msg-${i}`);
    }
    const all = logger.getLogs();
    assert.equal(all.length, 200);
    assert.equal(all[0].message, "msg-50");
    assert.equal(all[199].message, "msg-249");
    assert.equal(stored.length, 200);

    // Confirm batch size stays <= 100 per POST.
    let seenBatches = [];
    globalThis.fetch = async (_url, opts) => {
      seenBatches.push(JSON.parse(opts.body).entries.length);
      return { ok: true, status: 200 };
    };
    const r1 = await logger.flush();
    const r2 = await logger.flush();
    assert.equal(r1.sent, 100);
    assert.equal(r2.sent, 100);
    assert.deepEqual(seenBatches, [100, 100]);

    // loadFromStorage restores persisted logs cleanly.
    logger.resetForTests();
    const loaded = await logger.loadFromStorage();
    assert.equal(loaded, 200);
    assert.equal(logger.getLogs(3).length, 3);
    logger.clearLogs();
    assert.equal(logger.getLogs().length, 0);
  } finally {
    globalThis.browser = prevBrowser;
    globalThis.fetch = prevFetch;
    logger.resetForTests();
  }
});

test("logger flush never throws when backend is offline and buffers for recovery", async () => {
  logger.resetForTests();
  const prevFetch = globalThis.fetch;
  let online = false;
  let calls = 0;
  globalThis.fetch = async (_url, opts) => {
    calls += 1;
    if (!online) throw new TypeError("ECONNREFUSED");
    return { ok: true, status: 200, body: opts.body };
  };
  try {
    logger.info("offline", "buffered-1");
    logger.error("offline", "buffered-err");
    await new Promise((r) => setTimeout(r, 10));
    const failed = await logger.flush();
    assert.equal(failed.ok, false);
    assert.equal(failed.sent, 0);
    assert.equal(logger.getLogs().length, 2);

    online = true;
    const recovered = await logger.flush();
    assert.equal(recovered.ok, true);
    assert.equal(recovered.sent, 2);
    assert.ok(calls >= 2);
  } finally {
    globalThis.fetch = prevFetch;
    logger.resetForTests();
  }
});

test("live_monitor transitions connected -> idle -> stale -> backend_offline -> error", () => {
  liveMonitor.resetForTests();
  const t0 = 1_000_000;
  liveMonitor.recordLiveTab(1, "abc", "https://www.pathofexile.com/trade2/search/poe2/Test/abc/live", t0);
  liveMonitor.recordCapture(1, "abc", 2, undefined, t0);

  assert.equal(liveMonitor.getSnapshot(t0).status, "connected");
  assert.equal(liveMonitor.getSnapshot(t0 + 15 * 60 * 1000).status, "connected");
  assert.equal(liveMonitor.getSnapshot(t0 + 15 * 60 * 1000 + 1).status, "idle");
  assert.equal(liveMonitor.getSnapshot(t0 + 45 * 60 * 1000 + 1).status, "stale");

  liveMonitor.recordError(1, "abc", "HTTP 502", 502, t0 + 100);
  assert.equal(liveMonitor.getSnapshot(t0 + 200).status, "error");
  assert.equal(liveMonitor.getSnapshot(t0 + 200).errorCount, 1);

  liveMonitor.setBackendOnline(false);
  assert.equal(liveMonitor.getSnapshot(t0 + 200).status, "backend_offline");

  liveMonitor.setBackendOnline(true);
  liveMonitor.recordCapture(1, "abc", 1, undefined, t0 + 500);
  assert.equal(liveMonitor.getSnapshot(t0 + 600).status, "connected");

  liveMonitor.removeTab(1);
  assert.equal(liveMonitor.getSnapshot(t0 + 600).liveTabCount, 0);
  liveMonitor.resetForTests();
});

test("live_monitor enforces FIFO MAX_QUEUE=100 cap", () => {
  liveMonitor.resetForTests();
  for (let i = 0; i < 120; i += 1) {
    liveMonitor.enqueueRetry({ searchId: `s-${i}`, url: `http://127.0.0.1:8787/api/watchlists/s-${i}/live-hit`, body: { i }, tabId: 1, source: "live" }, 1000);
  }
  assert.equal(liveMonitor.getQueueDepth(), 100);
  const seen = [];
  return liveMonitor.flushRetries(async (url) => {
    seen.push(url);
    return { ok: true, status: 200 };
  }, 1000).then((res) => {
    assert.equal(res.sent, 100);
    assert.equal(res.remaining, 0);
    assert.ok(seen[0].includes("s-20"));
    assert.ok(seen[99].includes("s-119"));
    liveMonitor.resetForTests();
  });
});

test("live_monitor backoff flush retries on network/5xx and drops permanently on 400/404/422", async () => {
  liveMonitor.resetForTests();
  let now = 10_000;
  liveMonitor.enqueueRetry({ searchId: "s-net", url: "http://127.0.0.1:8787/a", body: { a: 1 }, tabId: 1, source: "live" }, now);
  liveMonitor.enqueueRetry({ searchId: "s-404", url: "http://127.0.0.1:8787/b", body: { b: 1 }, tabId: 1, source: "live" }, now);
  liveMonitor.enqueueRetry({ searchId: "s-400", url: "http://127.0.0.1:8787/c", body: { c: 1 }, tabId: 1, source: "live" }, now);
  liveMonitor.enqueueRetry({ searchId: "s-422", url: "http://127.0.0.1:8787/d", body: { d: 1 }, tabId: 1, source: "live" }, now);
  liveMonitor.enqueueRetry({ searchId: "s-500", url: "http://127.0.0.1:8787/e", body: { e: 1 }, tabId: 1, source: "live" }, now);

  // 1st attempt: network error on first item halts loop and sets backend_offline.
  const r1 = await liveMonitor.flushRetries(async () => { throw new Error("down"); }, now);
  assert.equal(r1.sent, 0);
  assert.equal(r1.remaining, 5);
  assert.equal(liveMonitor.getSnapshot(now).status, "backend_offline");

  // Before 2000ms backoff elapses, s-net is deferred while others run!
  const calls = [];
  const r2 = await liveMonitor.flushRetries(async (url) => {
    calls.push(url);
    if (url.endsWith("/b")) return { ok: false, status: 404 };
    if (url.endsWith("/c")) return { ok: false, status: 400 };
    if (url.endsWith("/d")) return { ok: false, status: 422 };
    if (url.endsWith("/e")) return { ok: false, status: 503 };
    return { ok: true, status: 200 };
  }, now + 1000);
  assert.equal(r2.dropped, 3);
  assert.equal(r2.deferred, 2);
  assert.equal(r2.remaining, 2);
  assert.equal(calls.includes("http://127.0.0.1:8787/a"), false);

  // After 2000ms backoff, both s-net and s-500 succeed and recover backendOnline.
  now += 3500;
  const r3 = await liveMonitor.flushRetries(async () => ({ ok: true, status: 200 }), now);
  assert.equal(r3.sent, 2);
  assert.equal(r3.remaining, 0);
  assert.equal(liveMonitor.getSnapshot(now).backendOnline, true);
  liveMonitor.resetForTests();
});

test("live_monitor autoRefresh is OFF by default and hard-pauses on HTTP 429", async () => {
  liveMonitor.resetForTests();
  const t0 = 1_000_000;
  liveMonitor.recordLiveTab(7, "live7", "https://www.pathofexile.com/trade2/search/poe2/Test/live7/live", t0);
  liveMonitor.recordLiveTab(8, "live8", "https://www.pathofexile.com/trade2/search/poe2/Test/live8/live", t0);

  let snap = liveMonitor.getSnapshot(t0);
  assert.equal(snap.tabs[0].autoRefresh, false);
  assert.equal(snap.tabs[1].autoRefresh, false);

  const refreshedIds = [];
  assert.equal(await liveMonitor.checkAutoRefresh(async (tab) => { refreshedIds.push(tab.tabId); return { ok: true }; }, t0 + 13 * 60 * 1000), 0);

  assert.equal(liveMonitor.setAutoRefresh(7, true, t0), true);
  // Not due before 12 minutes.
  assert.equal(await liveMonitor.checkAutoRefresh(async (tab) => { refreshedIds.push(tab.tabId); return { ok: true }; }, t0 + 11 * 60 * 1000), 0);
  // Due at 12 minutes -> hits 429 -> hard-paused!
  const fired = await liveMonitor.checkAutoRefresh(async (tab) => {
    refreshedIds.push(tab.tabId);
    return { ok: false, rateLimited: true, status: 429 };
  }, t0 + 12 * 60 * 1000);
  assert.equal(fired, 1);
  assert.deepEqual(refreshedIds, [7]);

  snap = liveMonitor.getSnapshot(t0 + 12 * 60 * 1000);
  const tab7 = snap.tabs.find((t) => t.tabId === 7);
  assert.equal(tab7.autoRefresh, false);
  assert.equal(tab7.autoRefreshPausedReason, "rate_limited_429");
  assert.equal(tab7.status, "error");

  // Never fires again after pause even 1 hour later.
  assert.equal(await liveMonitor.checkAutoRefresh(async (tab) => { refreshedIds.push(tab.tabId); return { ok: true }; }, t0 + 75 * 60 * 1000), 0);
  assert.deepEqual(refreshedIds, [7]);
  liveMonitor.resetForTests();
});

test("stream_tap enqueues retry on HTTP 500 and search_client flags 429", async () => {
  logger.resetForTests();
  liveMonitor.resetForTests();
  tabState.searchCache.clear();
  tabState.tabSearches.clear();
  const prevFetch = globalThis.fetch;
  const prevSafeGetTab = tabState.safeGetTab;
  const prevSaveCache = tabState.saveCacheToSession;
  const prevBadge = tabState.updateUnbootstrappedBadge;
  tabState.safeGetTab = async () => ({ id: 42, url: "https://www.pathofexile.com/trade2/search/poe2/Test/abc/live" });
  tabState.saveCacheToSession = async () => {};
  tabState.updateUnbootstrappedBadge = () => {};
  try {
    globalThis.fetch = async (url) => {
      if (url.includes("/api/watchlists/abc/live-hit")) return { ok: false, status: 500 };
      if (url.includes("/api/logs")) return { ok: true, status: 200 };
      return { ok: false, status: 429, headers: new Headers() };
    };
    await streamTap.handleFetchResponse(
      { tabId: 42, url: "https://www.pathofexile.com/api/trade2/fetch/id1?query=abc" },
      { result: [{ id: "id1", item: { name: "Test Ring" } }] }
    );
    assert.equal(liveMonitor.getQueueDepth(), 1);
    assert.equal(liveMonitor.getSnapshot().tabs[0].lastStatusCode, 500);

    tabState.searchCache.set("abc", tabState.synthesizeMeta({ searchId: "abc", league: "Test", origin: "https://www.pathofexile.com" }));
    const res429 = await searchClient.handleRefreshSoldIds({ tabId: 42, searchId: "abc" });
    assert.equal(res429.ok, false);
    assert.equal(res429.rateLimited, true);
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
