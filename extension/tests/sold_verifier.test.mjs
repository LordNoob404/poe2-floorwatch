import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { RateLimitPacer } = require("../ratelimit.js");
const { activeBootstrapUrls } = require("../bootstrapper.js");
const { verifySoldListings } = require("../lib/sold_verifier.js");

function makeSpyLogger() {
  const entries = [];
  return {
    entries,
    info: (scope, msg, meta, searchId) => entries.push({ level: "info", scope, msg, meta, searchId }),
    warn: (scope, msg, meta, searchId) => entries.push({ level: "warn", scope, msg, meta, searchId }),
    error: (scope, msg, meta, searchId) => entries.push({ level: "error", scope, msg, meta, searchId }),
  };
}

function makeFakePacer() {
  let clock = 10_000;
  const sleeps = [];
  const pacer = new RateLimitPacer({
    now: () => clock,
    sleep: async (ms) => {
      sleeps.push(ms);
      clock += ms;
    },
  });
  return { pacer, sleeps };
}

test("groups candidates by query_id into chunks of max 10 and defaults empty query_id to searchId", async () => {
  activeBootstrapUrls.clear();
  const candidates = [
    ...Array.from({ length: 12 }, (_, i) => ({ listing_id: `a${i + 1}`, query_id: "qA" })),
    { listing_id: "a1", query_id: "qA" }, // duplicate should be skipped
    { listing_id: "b1", query_id: "qB" },
    { listing_id: "b2", query_id: "" },
    { listing_id: "b3" },
  ];
  const fetchUrls = [];
  let postedBody = null;
  const { pacer, sleeps } = makeFakePacer();
  const logger = makeSpyLogger();

  const res = await verifySoldListings({
    searchId: "mainSearch",
    origin: "https://www.pathofexile.com",
    limit: 50,
    pacer,
    logger,
    fetchFn: async (url, init) => {
      if (url.includes("/verify-candidates")) {
        assert.equal(url, "http://127.0.0.1:8787/api/watchlists/mainSearch/verify-candidates?limit=50");
        return { ok: true, status: 200, json: async () => ({ search_id: "mainSearch", candidates }) };
      }
      if (url.includes("/fetch/")) {
        fetchUrls.push(url);
        const ids = url.split("/fetch/")[1].split("?")[0].split(",");
        assert.ok(ids.length <= 10, `chunk exceeded max 10: ${ids.length}`);
        return {
          ok: true,
          status: 200,
          headers: {},
          json: async () => ({ result: ids.map((id) => ({ id, listing: { price: { amount: 10, currency: "exalted" } } })) }),
        };
      }
      if (url.includes("/verify-sold")) {
        postedBody = JSON.parse(init.body);
        return {
          ok: true,
          status: 200,
          json: async () => ({ search_id: "mainSearch", verified_present: 15, verified_gone: 0, high_confidence_sold: 0, repriced: 0 }),
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    },
  });

  assert.deepEqual(fetchUrls, [
    "https://www.pathofexile.com/api/trade2/fetch/a1,a2,a3,a4,a5,a6,a7,a8,a9,a10?query=qA",
    "https://www.pathofexile.com/api/trade2/fetch/a11,a12?query=qA",
    "https://www.pathofexile.com/api/trade2/fetch/b1?query=qB",
    "https://www.pathofexile.com/api/trade2/fetch/b2,b3?query=mainSearch",
  ]);
  assert.deepEqual(sleeps, [1250, 1250, 1250]);
  assert.equal(postedBody.results.length, 15);
  assert.equal(res.ok, true);
  assert.equal(res.checked, 15);
  assert.equal(res.verified_present, 15);
  assert.ok(logger.entries.every((e) => e.scope === "sold"));
});

test("classifies null entries and absent IDs as gone, present items with price fields", async () => {
  activeBootstrapUrls.clear();
  let posted = null;
  const { pacer } = makeFakePacer();

  const res = await verifySoldListings({
    searchId: "s1",
    origin: "https://www.pathofexile.com",
    pacer,
    fetchFn: async (url, init) => {
      if (url.includes("/verify-candidates")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            candidates: [
              { listing_id: "present_num", query_id: "s1" },
              { listing_id: "gone_null", query_id: "s1" },
              { listing_id: "gone_absent", query_id: "s1" },
              { listing_id: "present_str_price", query_id: "s1" },
              { listing_id: "present_no_price", query_id: "s1" },
            ],
          }),
        };
      }
      if (url.includes("/fetch/")) {
        return {
          ok: true,
          status: 200,
          headers: {},
          json: async () => ({
            result: [
              { id: "present_num", listing: { price: { amount: 2.5, currency: "divine" } } },
              null,
              { id: "unrelated_id", listing: { price: { amount: 99, currency: "chaos" } } },
              { id: "present_str_price", listing: { price: { amount: "15", currency: " exalted " } } },
              { id: "present_no_price", listing: {} },
            ],
          }),
        };
      }
      if (url.includes("/verify-sold")) {
        posted = JSON.parse(init.body);
        return {
          ok: true,
          status: 200,
          json: async () => ({ verified_present: 3, verified_gone: 2, high_confidence_sold: 1, repriced: 1 }),
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    },
  });

  assert.deepEqual(posted.results, [
    { listing_id: "present_num", status: "present", price_amount: 2.5, price_currency: "divine" },
    { listing_id: "gone_null", status: "gone" },
    { listing_id: "gone_absent", status: "gone" },
    { listing_id: "present_str_price", status: "present", price_amount: 15, price_currency: "exalted" },
    { listing_id: "present_no_price", status: "present" },
  ]);
  assert.deepEqual(res, {
    ok: true,
    checked: 5,
    verified_present: 3,
    verified_gone: 2,
    high_confidence_sold: 1,
    repriced: 1,
  });
});

test("sets activeBootstrapUrls during fetch/json and clears afterward including on errors", async () => {
  activeBootstrapUrls.clear();
  const targetUrl = "https://www.pathofexile.com/api/trade2/fetch/id1?query=s2";
  const observed = { duringFetch: false, duringJson: false };
  const { pacer } = makeFakePacer();

  const okRes = await verifySoldListings({
    searchId: "s2",
    origin: "https://www.pathofexile.com",
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) {
        return { ok: true, status: 200, json: async () => ({ candidates: [{ listing_id: "id1", query_id: "s2" }] }) };
      }
      if (url === targetUrl) {
        observed.duringFetch = activeBootstrapUrls.has(targetUrl);
        return {
          ok: true,
          status: 200,
          headers: {},
          json: async () => {
            observed.duringJson = activeBootstrapUrls.has(targetUrl);
            return { result: [{ id: "id1" }] };
          },
        };
      }
      return { ok: true, status: 200, json: async () => ({ verified_present: 1, verified_gone: 0, high_confidence_sold: 0, repriced: 0 }) };
    },
  });
  assert.equal(okRes.ok, true);
  assert.equal(observed.duringFetch, true);
  assert.equal(observed.duringJson, true);
  assert.equal(activeBootstrapUrls.size, 0);

  let duringErrJson = false;
  const jsonErrRes = await verifySoldListings({
    searchId: "s2",
    origin: "https://www.pathofexile.com",
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) {
        return { ok: true, status: 200, json: async () => ({ candidates: [{ listing_id: "id1", query_id: "s2" }] }) };
      }
      return {
        ok: true,
        status: 200,
        headers: {},
        json: async () => {
          duringErrJson = activeBootstrapUrls.has(targetUrl);
          throw new SyntaxError("bad json");
        },
      };
    },
  });
  assert.equal(duringErrJson, true);
  assert.equal(jsonErrRes.ok, false);
  assert.equal(activeBootstrapUrls.size, 0);

  let duringReject = false;
  const netErrRes = await verifySoldListings({
    searchId: "s2",
    origin: "https://www.pathofexile.com",
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) {
        return { ok: true, status: 200, json: async () => ({ candidates: [{ listing_id: "id1", query_id: "s2" }] }) };
      }
      duringReject = activeBootstrapUrls.has(targetUrl);
      throw new TypeError("network down");
    },
  });
  assert.equal(duringReject, true);
  assert.equal(netErrRes.ok, false);
  assert.equal(activeBootstrapUrls.size, 0);
});

test("enforces RateLimitPacer near-limit sleep, retries single 429, and aborts on double 429", async () => {
  activeBootstrapUrls.clear();
  const { pacer, sleeps } = makeFakePacer();
  let fetchCount = 0;

  const okRes = await verifySoldListings({
    searchId: "s3",
    origin: "https://www.pathofexile.com",
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            candidates: [
              { listing_id: "id1", query_id: "q1" },
              { listing_id: "id2", query_id: "q2" },
            ],
          }),
        };
      }
      if (url.includes("/fetch/")) {
        fetchCount += 1;
        if (fetchCount === 1) {
          return { ok: false, status: 429, headers: { "Retry-After": "3" } };
        }
        if (fetchCount === 2) {
          return {
            ok: true,
            status: 200,
            headers: { "X-Rate-Limit-Ip": "12:4:60", "X-Rate-Limit-Ip-State": "11:4:0" },
            json: async () => ({ result: [{ id: "id1" }] }),
          };
        }
        return { ok: true, status: 200, headers: {}, json: async () => ({ result: [{ id: "id2" }] }) };
      }
      return { ok: true, status: 200, json: async () => ({ verified_present: 2, verified_gone: 0, high_confidence_sold: 0, repriced: 0 }) };
    },
  });
  assert.equal(okRes.ok, true);
  assert.equal(fetchCount, 3);
  assert.deepEqual(sleeps, [5000, 4500]);

  const dbl = makeFakePacer();
  const logger = makeSpyLogger();
  let dblCount = 0;
  let postedAfterAbort = false;
  const abortRes = await verifySoldListings({
    searchId: "s3",
    origin: "https://www.pathofexile.com",
    pacer: dbl.pacer,
    logger,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) {
        return { ok: true, status: 200, json: async () => ({ candidates: [{ listing_id: "id1", query_id: "q1" }] }) };
      }
      if (url.includes("/fetch/")) {
        dblCount += 1;
        return { ok: false, status: 429, headers: { "Retry-After": "2" } };
      }
      postedAfterAbort = true;
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });
  assert.equal(abortRes.ok, false);
  assert.equal(abortRes.rateLimited, true);
  assert.equal(dblCount, 2);
  assert.equal(postedAfterAbort, false);
  assert.deepEqual(dbl.sleeps, [4000]);
  assert.equal(activeBootstrapUrls.size, 0);
  assert.ok(logger.entries.some((e) => e.level === "warn" && e.scope === "sold" && e.meta && e.meta.status === 429));
});

test("falls back /api/trade2 -> /api/trade on HTTP 404 on chunk 0", async () => {
  activeBootstrapUrls.clear();
  const seenUrls = [];
  const { pacer } = makeFakePacer();

  const res = await verifySoldListings({
    searchId: "s_poe2",
    origin: "https://pathofexile2.com",
    apiPrefix: "/api/trade2",
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            candidates: [
              { listing_id: "id1", query_id: "q1" },
              { listing_id: "id2", query_id: "q2" },
            ],
          }),
        };
      }
      if (url.includes("/fetch/")) {
        seenUrls.push(url);
        if (url === "https://pathofexile2.com/api/trade2/fetch/id1?query=q1") {
          return { ok: false, status: 404, headers: {} };
        }
        const id = url.includes("id1") ? "id1" : "id2";
        return { ok: true, status: 200, headers: {}, json: async () => ({ result: [{ id }] }) };
      }
      return { ok: true, status: 200, json: async () => ({ verified_present: 2, verified_gone: 0, high_confidence_sold: 0, repriced: 0 }) };
    },
  });

  assert.equal(res.ok, true);
  assert.deepEqual(seenUrls, [
    "https://pathofexile2.com/api/trade2/fetch/id1?query=q1",
    "https://pathofexile2.com/api/trade/fetch/id1?query=q1",
    "https://pathofexile2.com/api/trade/fetch/id2?query=q2",
  ]);
  assert.equal(activeBootstrapUrls.size, 0);
});

test("returns zeros cleanly when no candidates exist and rejects malformed payload without posting", async () => {
  activeBootstrapUrls.clear();
  let tradeCalled = false;
  let postCalled = false;
  const { pacer } = makeFakePacer();

  const emptyRes = await verifySoldListings({
    searchId: "s_empty",
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) return { ok: true, status: 200, json: async () => ({ candidates: [] }) };
      if (url.includes("/fetch/")) tradeCalled = true;
      if (url.includes("/verify-sold")) postCalled = true;
      throw new Error(`Unexpected URL: ${url}`);
    },
  });
  assert.deepEqual(emptyRes, { ok: true, checked: 0, verified_present: 0, verified_gone: 0, high_confidence_sold: 0, repriced: 0 });
  assert.equal(tradeCalled, false);
  assert.equal(postCalled, false);

  let postedMalformed = false;
  const badPayloadRes = await verifySoldListings({
    searchId: "s_bad",
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/verify-candidates")) {
        return { ok: true, status: 200, json: async () => ({ candidates: [{ listing_id: "id1", query_id: "s_bad" }] }) };
      }
      if (url.includes("/fetch/")) {
        return { ok: true, status: 200, headers: {}, json: async () => ({ error: { message: "maintenance" } }) };
      }
      postedMalformed = true;
      return { ok: true, status: 200, json: async () => ({}) };
    },
  });
  assert.equal(badPayloadRes.ok, false);
  assert.equal(postedMalformed, false);
});