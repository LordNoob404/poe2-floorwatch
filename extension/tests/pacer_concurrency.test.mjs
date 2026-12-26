import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const rl = require("../ratelimit.js");
const logger = require("../lib/logger.js");
const liveMonitor = require("../lib/live_monitor.js");
require("../lib/constants.js");
require("../lib/domains.js");
const bootstrapper = require("../bootstrapper.js");
const tabState = require("../lib/tab_state.js");
const searchClient = require("../lib/search_client.js");
const soldVerifier = require("../lib/sold_verifier.js");
const streamTap = require("../lib/stream_tap.js");
const stratified = require("../lib/stratified.js");

function installFakeClock(pacer, startMs = 10_000) {
  let clock = startMs;
  const sleeps = [];
  pacer.now = () => clock;
  pacer.sleep = async (ms) => {
    sleeps.push(ms);
    clock += ms;
  };
  return { getNow: () => clock, sleeps };
}

test("concurrent bootstrapper, sold_verifier, and search_client serialize via shared pacer and obey 429 penalty", async () => {
  rl.resetSharedPacer();
  bootstrapper.activeBootstrapUrls.clear();
  const shared = rl.getSharedPacer();
  const { getNow } = installFakeClock(shared, 10_000);

  const gggEvents = [];
  let searchCallCount = 0;
  const prevFetch = globalThis.fetch;

  const sharedFetch = async (url, init) => {
    if (url.includes("/verify-candidates")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          candidates: [
            { listing_id: "v1", query_id: "qv1" },
            { listing_id: "v2", query_id: "qv2" },
          ],
        }),
      };
    }
    if (url.includes("/verify-sold")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ verified_present: 2, verified_gone: 0, high_confidence_sold: 0, repriced: 0 }),
      };
    }
    if (url.includes("/api/watchlists/bootstrap")) {
      const payload = JSON.parse(init.body);
      return {
        ok: true,
        status: 200,
        json: async () => ({
          search_id: payload.search_id,
          ingested: payload.items.length,
          quarantined: 0,
          model_mode: "pareto_only",
          cv_mdape: null,
        }),
      };
    }
    if (url.includes("/api/trade2/fetch/")) {
      const at = getNow();
      gggEvents.push({ kind: "fetch", url, at });
      const ids = url.split("/fetch/")[1].split("?")[0].split(",");
      return {
        ok: true,
        status: 200,
        headers: {},
        json: async () => ({ result: ids.map((id) => ({ id })) }),
      };
    }
    if (url.includes("/api/trade2/search/")) {
      searchCallCount += 1;
      const at = getNow();
      gggEvents.push({ kind: "search", url, at });
      if (searchCallCount === 1) {
        return {
          ok: false,
          status: 429,
          headers: { "Retry-After": "4" },
        };
      }
      return {
        ok: true,
        status: 200,
        headers: {},
        json: async () => ({ id: "qs2", result: ["s1"], total: 1 }),
      };
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  globalThis.fetch = sharedFetch;
  try {
    const meta = {
      searchId: "qs1",
      league: "Standard",
      origin: "https://www.pathofexile.com",
      apiPrefix: "/api/trade2",
    };

    const [searchRes, bootRes, verifyRes] = await Promise.all([
      searchClient.postTradeSearchQuery(meta, { status: { option: "online" } }, { price: "asc" }),
      bootstrapper.startBootstrap({
        searchId: "b1",
        label: "Boot",
        league: "Standard",
        origin: "https://www.pathofexile.com",
        fetchEntries: [
          { id: "bi1", queryId: "qb1" },
          { id: "bi2", queryId: "qb2" },
        ],
        fetchFn: sharedFetch,
      }),
      soldVerifier.verifySoldListings({
        searchId: "vsearch",
        origin: "https://www.pathofexile.com",
        fetchFn: sharedFetch,
      }),
    ]);

    assert.equal(searchRes, null);
    assert.equal(bootRes.status, "completed");
    assert.equal(verifyRes.ok, true);
    assert.equal(gggEvents.length, 5);

    const sorted = [...gggEvents].sort((a, b) => a.at - b.at);
    // First event is the search POST that returned 429 with Retry-After: 4 => 6000ms penalty.
    const penaltyEventIdx = sorted.findIndex((e) => e.kind === "search");
    assert.ok(penaltyEventIdx >= 0);

    for (let i = 1; i < sorted.length; i += 1) {
      const gap = sorted[i].at - sorted[i - 1].at;
      assert.ok(
        gap >= rl.MIN_DELAY_MS,
        `Expected gap >= ${rl.MIN_DELAY_MS}ms between ${sorted[i - 1].url} and ${sorted[i].url}, got ${gap}ms`
      );
      if (i === penaltyEventIdx + 1) {
        assert.ok(
          gap >= 6000,
          `Expected post-429 gap >= 6000ms across jobs, got ${gap}ms`
        );
      }
    }
  } finally {
    globalThis.fetch = prevFetch;
    bootstrapper.activeBootstrapUrls.clear();
    rl.resetSharedPacer();
  }
});

test("RateLimitPacer waitNext supports cancellation in 100ms slices and recovers queue after errors", async () => {
  let clock = 5000;
  let cancelled = false;
  const slices = [];
  const pacer = new rl.RateLimitPacer({
    now: () => clock,
    sleep: async (ms) => {
      slices.push(ms);
      clock += ms;
      if (slices.length === 2) cancelled = true;
    },
  });
  pacer.lastRequestMs = 5000;

  const cancelledWait = await pacer.waitNext({ isCancelled: () => cancelled });
  assert.equal(cancelledWait, 0);
  assert.deepEqual(slices, [100, 100]);
  assert.equal(pacer.lastRequestMs, 5000);

  // Queue must recover cleanly when one waiter's sleep throws.
  let sleepCalls = 0;
  const errPacer = new rl.RateLimitPacer({
    now: () => 1000,
    sleep: async () => {
      sleepCalls += 1;
      if (sleepCalls === 1) {
        throw new Error("sleep boom");
      }
    },
  });
  errPacer.lastRequestMs = 1000;
  const first = errPacer.waitNext();
  const second = errPacer.waitNext();
  await assert.rejects(first, /sleep boom/);
  const secondWait = await second;
  assert.equal(secondWait, rl.MIN_DELAY_MS);
  assert.equal(sleepCalls, 2);
});

test("activeBootstrapUrls is ref-counted for overlapping requests", () => {
  const urls = bootstrapper.activeBootstrapUrls;
  urls.clear();
  const target = "https://www.pathofexile.com/api/trade2/fetch/x?query=q1";

  assert.equal(urls.has(target), false);
  assert.equal(urls.count(target), 0);
  assert.equal(urls.size, 0);

  urls.add(target);
  urls.add(target);
  assert.equal(urls.has(target), true);
  assert.equal(urls.count(target), 2);
  assert.equal(urls.size, 1);

  assert.equal(urls.delete(target), true);
  assert.equal(urls.has(target), true);
  assert.equal(urls.count(target), 1);
  assert.equal(urls.size, 1);

  assert.equal(urls.delete(target), true);
  assert.equal(urls.has(target), false);
  assert.equal(urls.count(target), 0);
  assert.equal(urls.size, 0);
  assert.equal(urls.delete(target), false);
});

test("tryPassiveIngest aborts cleanly on timeout and marks backend offline", async () => {
  logger.resetForTests();
  liveMonitor.resetForTests();
  liveMonitor.setBackendOnline(true);

  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevClearTimeout = globalThis.clearTimeout;
  let capturedTimeoutMs = null;
  let clearedTimer = false;
  let aborted = false;

  globalThis.setTimeout = (fn, ms) => {
    capturedTimeoutMs = ms;
    return prevSetTimeout(fn, 15);
  };
  globalThis.clearTimeout = (id) => {
    clearedTimer = true;
    return prevClearTimeout(id);
  };
  globalThis.fetch = (_url, init) =>
    new Promise((_resolve, reject) => {
      assert.ok(init && init.signal, "Expected AbortSignal on passive-ingest fetch");
      init.signal.addEventListener("abort", () => {
        aborted = true;
        const err = new Error("The operation was aborted.");
        err.name = "AbortError";
        reject(err);
      });
    });

  try {
    const res = await streamTap.tryPassiveIngest({
      searchId: "timeout_s1",
      league: "Standard",
      searchUrl: "https://www.pathofexile.com/trade2/search/poe2/Standard/timeout_s1",
      items: [{ id: "i1" }],
    });
    assert.equal(res, true);
    assert.equal(capturedTimeoutMs, 4000);
    assert.equal(aborted, true);
    assert.equal(clearedTimer, true);
    assert.equal(liveMonitor.getSnapshot().backendOnline, false);
  } finally {
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.clearTimeout = prevClearTimeout;
    liveMonitor.resetForTests();
    logger.resetForTests();
  }
});

test("handleRefreshSoldIds enforces AbortController timeout on backend /refresh-ids call", async () => {
  rl.resetSharedPacer();
  const shared = rl.getSharedPacer();
  installFakeClock(shared, 1000);
  logger.resetForTests();
  tabState.searchCache.clear();
  tabState.tabSearches.clear();
  tabState.searchCache.set("ref1", tabState.synthesizeMeta({
    searchId: "ref1",
    league: "Standard",
    origin: "https://www.pathofexile.com",
  }));

  const prevFetch = globalThis.fetch;
  const prevSetTimeout = globalThis.setTimeout;
  const prevClearTimeout = globalThis.clearTimeout;
  const prevLoadCache = tabState.loadCacheFromSession;
  tabState.loadCacheFromSession = async () => {};

  let backendTimeoutMs = null;
  let clearedBackendTimer = false;
  let backendAborted = false;

  globalThis.setTimeout = (fn, ms) => {
    if (ms === 15000) {
      backendTimeoutMs = ms;
      return prevSetTimeout(fn, 15);
    }
    return prevSetTimeout(fn, ms);
  };
  globalThis.clearTimeout = (id) => {
    clearedBackendTimer = true;
    return prevClearTimeout(id);
  };
  globalThis.fetch = (url, init) => {
    if (url.includes("/api/trade2/search/")) {
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: {},
        json: async () => ({ id: "ref1", result: ["id1", "id2"], total: 2 }),
      });
    }
    if (url.includes("/refresh-ids")) {
      return new Promise((_resolve, reject) => {
        assert.ok(init && init.signal, "Expected AbortSignal on /refresh-ids fetch");
        init.signal.addEventListener("abort", () => {
          backendAborted = true;
          const err = new Error("The operation was aborted.");
          err.name = "AbortError";
          reject(err);
        });
      });
    }
    return Promise.resolve({ ok: true, status: 200 });
  };

  try {
    const res = await searchClient.handleRefreshSoldIds({ tabId: 9, searchId: "ref1" });
    assert.equal(res.ok, false);
    assert.equal(backendTimeoutMs, 15000);
    assert.equal(backendAborted, true);
    assert.equal(clearedBackendTimer, true);
  } finally {
    globalThis.fetch = prevFetch;
    globalThis.setTimeout = prevSetTimeout;
    globalThis.clearTimeout = prevClearTimeout;
    tabState.loadCacheFromSession = prevLoadCache;
    tabState.searchCache.clear();
    tabState.tabSearches.clear();
    logger.resetForTests();
    rl.resetSharedPacer();
  }
});

test("stratified.js relies on shared pacer with no hardcoded 1500ms setTimeout", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const src = fs.readFileSync(path.join(import.meta.dirname, "..", "lib", "stratified.js"), "utf8");
  assert.equal(src.includes("setTimeout(resolve, 1500)"), false);
  assert.equal(typeof stratified.buildStratifiedIds, "function");
});
