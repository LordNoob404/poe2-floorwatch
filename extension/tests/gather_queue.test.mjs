import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const rl = require("../ratelimit.js");
require("../lib/constants.js");
require("../lib/domains.js");
const bootstrapper = require("../bootstrapper.js");
const gatherQueueMod = require("../lib/gather_queue.js");
const periodicSweepMod = require("../lib/periodic_sweep.js");

function makeMemoryStorage() {
  const data = {};
  return {
    data,
    async get(keys) {
      if (!keys) return { ...data };
      const out = {};
      for (const k of Array.isArray(keys) ? keys : [keys]) {
        if (k in data) out[k] = data[k];
      }
      return out;
    },
    async set(patch) {
      Object.assign(data, patch);
    },
  };
}

function makeFakeLogger() {
  const entries = [];
  const rec = (level) => (scope, msg, meta, searchId) => entries.push({ level, scope, msg, meta, searchId });
  return { entries, info: rec("info"), warn: rec("warn"), error: rec("error") };
}

function makeFakePacer(startMs = 10_000) {
  let clock = startMs;
  const pacer = new rl.RateLimitPacer({
    now: () => clock,
    sleep: async (ms) => { clock += ms; },
    minDelayMs: 1250,
  });
  return { pacer, getNow: () => clock, advance: (ms) => { clock += ms; } };
}

function jsonResp(body, status = 200, headers = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers,
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

test("buildMultiBandSlices without priorExalt produces price_asc, newest, clean, and corrupted slices", () => {
  const baseQuery = { status: { option: "securable" }, name: "Alpha's Howl" };
  const slices = gatherQueueMod.buildMultiBandSlices(baseQuery, null);
  assert.deepEqual(slices.map((s) => s.name), ["price_asc", "newest", "clean_newest", "corrupted_newest"]);
  assert.deepEqual(slices[0].sort, { price: "asc" });
  assert.deepEqual(slices[1].sort, { indexed: "desc" });
  assert.equal(slices[2].query.filters.misc_filters.filters.corrupted.option, "false");
  assert.equal(slices[3].query.filters.misc_filters.filters.corrupted.option, "true");
  // Ensure baseQuery is not mutated.
  assert.equal(baseQuery.filters, undefined);
});

test("buildMultiBandSlices with priorExalt anchors low/mid/high bands and respects existing corrupted filter", () => {
  const baseQuery = { status: { option: "securable" }, type: "Helm" };
  const slices = gatherQueueMod.buildMultiBandSlices(baseQuery, 100);
  assert.deepEqual(slices.map((s) => s.name), ["price_low", "price_mid", "price_high", "clean_newest", "corrupted_newest"]);
  assert.equal(slices[0].query.filters.trade_filters.filters.price.max, 90);
  assert.equal(slices[1].query.filters.trade_filters.filters.price.min, 90);
  assert.equal(slices[1].query.filters.trade_filters.filters.price.max, 125);
  assert.equal(slices[2].query.filters.trade_filters.filters.price.min, 125);

  const lockedQuery = {
    status: { option: "securable" },
    filters: { misc_filters: { filters: { corrupted: { option: "true" } } } },
  };
  const lockedSlices = gatherQueueMod.buildMultiBandSlices(lockedQuery, 200);
  assert.deepEqual(lockedSlices.map((s) => s.name), ["price_low", "price_mid", "price_high", "newest"]);
});

test("recently fetched listing_id deduplication skips unchanged IDs across slices and expires after TTL", async () => {
  const { pacer, advance } = makeFakePacer();
  const logger = makeFakeLogger();
  const storage = makeMemoryStorage();
  const activeUrls = new bootstrapper.RefCountedUrlSet();
  const fetchedBatches = [];

  let searchIdx = 0;
  const searchResponses = [
    ["a1", "a2", "a3"],
    ["a2", "a3", "a4"],
    ["a4", "a5"],
    ["a5", "a6"],
  ];

  const fetchFn = async (url) => {
    if (url.includes("/api/trade2/search/")) {
      const ids = searchResponses[searchIdx % searchResponses.length];
      searchIdx += 1;
      return jsonResp({ id: `q${searchIdx}`, result: ids, total: ids.length });
    }
    if (url.includes("/api/trade2/fetch/")) {
      const ids = url.split("/fetch/")[1].split("?")[0].split(",");
      fetchedBatches.push(ids);
      return jsonResp({ result: ids.map((id) => ({ id })) });
    }
    if (url.includes("/api/watchlists/bootstrap")) {
      return jsonResp({ ingested: 1, quarantined: 0, model_mode: "pareto_only" });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const q = gatherQueueMod.createGatherQueue({
    pacer, activeBootstrapUrls: activeUrls, fetchFn, logger, storage,
    backendUrl: "http://127.0.0.1:8787", recentTtlMs: 60_000, now: () => pacer.now(),
  });

  q.enqueue({ id: "s1", searchId: "s1", itemName: "Test Item", league: "Standard", baseQuery: { name: "Test" } });
  const snap1 = await q.start();
  assert.equal(snap1.items[0].status, "done");
  assert.equal(snap1.items[0].fetched, 6); // a1..a6
  assert.equal(snap1.items[0].skipped, 4); // a2, a3, a4, a5 skipped across slices
  assert.deepEqual(fetchedBatches, [["a1", "a2", "a3"], ["a4"], ["a5"], ["a6"]]);
  assert.equal(activeUrls.size, 0);

  // Advance past TTL and re-enqueue -> IDs should be fetched again (0 skipped).
  advance(61_000);
  searchIdx = 0;
  q.enqueue({ id: "s1", searchId: "s1", itemName: "Test Item", league: "Standard", baseQuery: { name: "Test" } });
  const snap2 = await q.runSingleSlice({ id: "s1" }, { sliceName: "newest", cap: 40 });
  assert.equal(snap2.ok, true);
  assert.equal(snap2.fetched, 3);
  assert.equal(snap2.skipped, 0);
});

test("gatherQueue serializes via shared pacer and enforces perItemCap and perRunCap", async () => {
  const { pacer, getNow } = makeFakePacer();
  const activeUrls = new bootstrapper.RefCountedUrlSet();
  const requestTimes = [];
  let maxActiveDuringFetch = 0;

  const fetchFn = async (url) => {
    if (url.includes("/api/trade2/search/")) {
      requestTimes.push({ kind: "search", at: getNow() });
      maxActiveDuringFetch = Math.max(maxActiveDuringFetch, activeUrls.size);
      const ids = Array.from({ length: 30 }, (_, i) => `id_${requestTimes.length}_${i}`);
      return jsonResp({ id: "q1", result: ids, total: 30 });
    }
    if (url.includes("/api/trade2/fetch/")) {
      requestTimes.push({ kind: "fetch", at: getNow() });
      maxActiveDuringFetch = Math.max(maxActiveDuringFetch, activeUrls.size);
      const ids = url.split("/fetch/")[1].split("?")[0].split(",");
      return jsonResp({ result: ids.map((id) => ({ id })) });
    }
    if (url.includes("/api/watchlists/bootstrap")) {
      return jsonResp({ ingested: 1 });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const q = gatherQueueMod.createGatherQueue({
    pacer, activeBootstrapUrls: activeUrls, fetchFn, logger: makeFakeLogger(), storage: makeMemoryStorage(),
    perItemCap: 20, perRunCap: 30, now: getNow,
  });

  q.enqueue({ id: "it1", searchId: "it1", league: "Standard", baseQuery: { name: "One" }, itemCap: 100 });
  q.enqueue({ id: "it2", searchId: "it2", league: "Standard", baseQuery: { name: "Two" }, itemCap: 100 });
  const snap = await q.start();

  assert.equal(snap.items[0].fetched, 20); // clamped to perItemCap
  assert.equal(snap.items[1].fetched, 10); // remaining perRunCap (30 - 20)
  assert.equal(snap.runFetched, 30);
  assert.ok(maxActiveDuringFetch >= 1);
  assert.equal(activeUrls.size, 0);

  for (let i = 1; i < requestTimes.length; i += 1) {
    assert.ok(
      requestTimes[i].at - requestTimes[i - 1].at >= 1250,
      `Expected >=1250ms pacing gap, got ${requestTimes[i].at - requestTimes[i - 1].at}ms`
    );
  }
});

test("gatherQueue hard-pauses immediately on HTTP 429 and active penalty headers", async () => {
  // Case 1: 429 on /fetch/
  const fp1 = makeFakePacer();
  const logger1 = makeFakeLogger();
  let fetchCalls1 = 0;
  const q1 = gatherQueueMod.createGatherQueue({
    pacer: fp1.pacer, activeBootstrapUrls: new bootstrapper.RefCountedUrlSet(), logger: logger1, storage: makeMemoryStorage(),
    fetchFn: async (url) => {
      if (url.includes("/search/")) return jsonResp({ id: "q429", result: Array.from({ length: 20 }, (_, i) => `x${i}`), total: 20 });
      if (url.includes("/fetch/")) {
        fetchCalls1 += 1;
        return jsonResp({}, 429, { "Retry-After": "10" });
      }
      return jsonResp({});
    },
    now: fp1.getNow,
  });
  q1.enqueue({ id: "i429", searchId: "i429", league: "Standard", baseQuery: { name: "X" } });
  const snap1 = await q1.start();
  assert.equal(snap1.paused, true);
  assert.equal(snap1.pauseReason, "rate_limited_429");
  assert.equal(snap1.items[0].status, "paused");
  assert.equal(fetchCalls1, 1); // no automatic retry
  assert.ok(logger1.entries.some((e) => e.level === "warn" && e.msg.includes("rate_limited_429")));

  // Case 2: active penalty header on /search/ with HTTP 200
  const fp2 = makeFakePacer();
  const logger2 = makeFakeLogger();
  let searchCalls2 = 0;
  const q2 = gatherQueueMod.createGatherQueue({
    pacer: fp2.pacer, activeBootstrapUrls: new bootstrapper.RefCountedUrlSet(), logger: logger2, storage: makeMemoryStorage(),
    fetchFn: async (url) => {
      if (url.includes("/search/")) {
        searchCalls2 += 1;
        return jsonResp({ id: "qp", result: ["p1"], total: 1 }, 200, { "X-Rate-Limit-Ip-State": "5:10:30" });
      }
      throw new Error("Should not call /fetch/ after penalty header");
    },
    now: fp2.getNow,
  });
  q2.enqueue({ id: "ip", searchId: "ip", league: "Standard", baseQuery: { name: "P" } });
  const snap2 = await q2.start();
  assert.equal(snap2.paused, true);
  assert.equal(snap2.pauseReason, "active_penalty");
  assert.equal(snap2.items[0].status, "paused");
  assert.equal(searchCalls2, 1);
  assert.ok(logger2.entries.some((e) => e.level === "warn" && e.msg.includes("active_penalty")));
});

test("queue persists to storage.local and supports remove, pause, resume, clearCompleted", async () => {
  const storage = makeMemoryStorage();
  const fp = makeFakePacer();
  const q = gatherQueueMod.createGatherQueue({
    pacer: fp.pacer, storage, logger: makeFakeLogger(),
    fetchFn: async (url) => (url.includes("/search/") ? jsonResp({ id: "q1", result: ["z1"], total: 1 }) : jsonResp({ result: [{ id: "z1" }] })),
  });
  q.enqueue({ id: "a", searchId: "a", league: "Standard", baseQuery: { name: "A" } });
  q.enqueue({ id: "b", searchId: "b", league: "Standard", baseQuery: { name: "B" } });
  assert.equal(q.remove("b"), true);
  assert.equal(q.remove("missing"), false);
  await q.start();
  assert.equal(q.clearCompleted(), 1);
  assert.equal(q.getSnapshot().items.length, 0);

  // Persist & reload check
  q.enqueue({ id: "c", searchId: "c", league: "Standard", baseQuery: { name: "C" } });
  await new Promise((r) => setTimeout(r, 10));
  const qReload = gatherQueueMod.createGatherQueue({ pacer: fp.pacer, storage, logger: makeFakeLogger(), fetchFn: async () => jsonResp({}) });
  await qReload.load();
  assert.equal(qReload.getSnapshot().items.length, 1);
  assert.equal(qReload.getSnapshot().items[0].id, "c");
});

test("periodicSweep is OFF by default, clamps interval, skips offline, runs gentle tick, and pauses on 429", async () => {
  const storage = makeMemoryStorage();
  const logger = makeFakeLogger();
  let backendOnline = false;
  let verifyCalls = [];
  let singleSliceCalls = [];
  let sliceShould429 = false;

  const mockQueue = {
    getSnapshot: () => ({
      paused: false,
      pauseReason: null,
      items: [{ id: "w1", searchId: "w1", origin: "https://www.pathofexile.com", apiPrefix: "/api/trade2", baseQuery: { name: "Coil" }, status: "done" }],
    }),
    runSingleSlice: async (item, opts) => {
      singleSliceCalls.push({ id: item.id, opts });
      if (sliceShould429) return { ok: false, rateLimited: true, pauseReason: "rate_limited_429" };
      return { ok: true, fetched: 5, skipped: 2 };
    },
  };
  const mockVerifier = {
    verifySoldListings: async (args) => {
      verifyCalls.push(args);
      return { ok: true, checked: 8 };
    },
  };
  const fetchFn = async (url) => {
    if (url.endsWith("/api/health")) {
      return backendOnline ? jsonResp({ ok: true }) : jsonResp({ ok: false }, 503);
    }
    throw new Error(`Unexpected URL: ${url}`);
  };

  const sweep = periodicSweepMod.createPeriodicSweep({
    queue: mockQueue, soldVerifier: mockVerifier, logger, storage, fetchFn, intervalMinutes: 10,
  });

  // OFF by default and clamped to 30..120
  assert.equal(sweep.getSnapshot().enabled, false);
  assert.equal(sweep.getSnapshot().intervalMinutes, 30);
  const offRes = await sweep.runTick();
  assert.equal(offRes.skipped, true);
  assert.equal(offRes.reason, "disabled");

  // Explicit opt-in with interval > 120 clamps to 120
  const cfg = await sweep.configure({ enabled: true, intervalMinutes: 200 });
  assert.equal(cfg.enabled, true);
  assert.equal(cfg.intervalMinutes, 120);

  // Skips cleanly when backend offline
  const offlineRes = await sweep.runTick();
  assert.equal(offlineRes.skipped, true);
  assert.equal(offlineRes.reason, "backend_offline");
  assert.equal(singleSliceCalls.length, 0);
  assert.equal(verifyCalls.length, 0);

  // Runs gentle tick when backend online
  backendOnline = true;
  const okRes = await sweep.runTick();
  assert.equal(okRes.ok, true);
  assert.equal(okRes.gathered, 5);
  assert.equal(okRes.verified, 8);
  assert.equal(singleSliceCalls[0].opts.sliceName, "newest");
  assert.ok(singleSliceCalls[0].opts.cap <= 40);
  assert.ok(verifyCalls[0].limit <= 20);

  // Pauses and disables on 429
  sliceShould429 = true;
  const rlRes = await sweep.runTick();
  assert.equal(rlRes.paused, true);
  assert.equal(rlRes.rateLimited, true);
  assert.equal(sweep.getSnapshot().enabled, false);
  assert.equal(sweep.getSnapshot().pausedReason, "rate_limited_429");
  sweep.stopTimer();
});
