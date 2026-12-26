import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const {
  MIN_DELAY_MS,
  parseRuleHeader,
  parseStateHeader,
  parseRateLimitHeaders,
  computeDelayMs,
  RateLimitPacer,
} = require("../ratelimit.js");

const {
  activeBootstrapUrls,
  startBootstrap,
} = require("../bootstrapper.js");

test("parseRuleHeader parses multi-window GGG policy header", () => {
  const rules = parseRuleHeader("12:4:60,16:12:300");
  assert.deepEqual(rules, [
    { maxHits: 12, periodSec: 4, penaltySec: 60 },
    { maxHits: 16, periodSec: 12, penaltySec: 300 },
  ]);
  assert.deepEqual(parseRuleHeader(""), []);
  assert.deepEqual(parseRuleHeader(null), []);
  assert.deepEqual(parseRuleHeader("bad,10:5:30"), [{ maxHits: 10, periodSec: 5, penaltySec: 30 }]);
});

test("parseStateHeader parses multi-window GGG state header", () => {
  const states = parseStateHeader("5:4:0,5:12:0");
  assert.deepEqual(states, [
    { currentHits: 5, periodSec: 4, activePenaltySec: 0 },
    { currentHits: 5, periodSec: 12, activePenaltySec: 0 },
  ]);
});

test("parseRateLimitHeaders reads headers case-insensitively for objects and Headers", () => {
  const fromObject = parseRateLimitHeaders({
    "x-rate-limit-ip": "12:4:60,16:12:300",
    "X-Rate-Limit-Ip-State": "5:4:0,5:12:0",
    "x-rate-limit-account": "8:5:120",
    "x-rate-limit-account-state": "2:5:0",
    "retry-after": "15",
  });
  assert.equal(fromObject.ipRules.length, 2);
  assert.equal(fromObject.ipState.length, 2);
  assert.equal(fromObject.accountRules.length, 1);
  assert.equal(fromObject.accountState[0].currentHits, 2);
  assert.equal(fromObject.retryAfterSec, 15);

  const hdrs = new Headers({
    "X-Rate-Limit-Ip": "12:4:60",
    "X-Rate-Limit-Ip-State": "3:4:0",
    "Retry-After": "9",
  });
  const fromHeaders = parseRateLimitHeaders(hdrs);
  assert.equal(fromHeaders.ipRules[0].maxHits, 12);
  assert.equal(fromHeaders.ipState[0].currentHits, 3);
  assert.equal(fromHeaders.retryAfterSec, 9);
});

test("normal pacing enforces >= 1250 ms floor since lastRequestMs", () => {
  assert.equal(MIN_DELAY_MS, 1250);

  const resImmediate = computeDelayMs({
    status: 200,
    headers: {
      "X-Rate-Limit-Ip": "12:4:60,16:12:300",
      "X-Rate-Limit-Ip-State": "5:4:0,5:12:0",
    },
    nowMs: 10000,
    lastRequestMs: 10000,
  });
  assert.equal(resImmediate.delayMs, 1250);
  assert.equal(resImmediate.reason, "min_delay");
  assert.equal(resImmediate.rateLimited, false);

  const resPartial = computeDelayMs({
    status: 200,
    headers: {
      "X-Rate-Limit-Ip": "12:4:60",
      "X-Rate-Limit-Ip-State": "2:4:0",
    },
    nowMs: 10500,
    lastRequestMs: 10000,
  });
  assert.equal(resPartial.delayMs, 750);
  assert.equal(resPartial.reason, "min_delay");
});

test("near-limit bucket (currentHits >= maxHits - 1) pauses periodSec * 1000 + 500", () => {
  const res = computeDelayMs({
    status: 200,
    headers: {
      "X-Rate-Limit-Ip": "12:4:60,16:12:300",
      "X-Rate-Limit-Ip-State": "11:4:0,6:12:0",
    },
    nowMs: 10000,
    lastRequestMs: 10000,
  });
  assert.equal(res.delayMs, 4500);
  assert.equal(res.reason, "near_limit");
  assert.equal(res.rateLimited, false);

  // Account window near limit on longer period takes precedence.
  const resAccount = computeDelayMs({
    status: 200,
    headers: {
      "X-Rate-Limit-Ip": "12:4:60",
      "X-Rate-Limit-Ip-State": "11:4:0",
      "X-Rate-Limit-Account": "16:12:300",
      "X-Rate-Limit-Account-State": "16:12:0",
    },
    nowMs: 10000,
    lastRequestMs: 10000,
  });
  assert.equal(resAccount.delayMs, 12500);
  assert.equal(resAccount.reason, "near_limit");
});

test("active penalty header triggers penalty * 1000 + 2000", () => {
  const res = computeDelayMs({
    status: 200,
    headers: {
      "X-Rate-Limit-Ip": "12:4:60,16:12:300",
      "X-Rate-Limit-Ip-State": "12:4:60,5:12:0",
    },
    nowMs: 10000,
    lastRequestMs: 10000,
  });
  assert.equal(res.delayMs, 62000);
  assert.equal(res.reason, "active_penalty");
  assert.equal(res.rateLimited, false);
});

test("single HTTP 429 with Retry-After pauses retryAfter * 1000 + 2000 and does NOT abort", async () => {
  let clock = 50000;
  const sleeps = [];
  const pacer = new RateLimitPacer({
    now: () => clock,
    sleep: async (ms) => {
      sleeps.push(ms);
      clock += ms;
    },
  });

  const first = pacer.recordResponse(429, { "Retry-After": "10" });
  assert.equal(first.delayMs, 12000);
  assert.equal(first.reason, "rate_limited_429");
  assert.equal(first.abort, false);
  assert.equal(first.error, null);

  const waited = await pacer.waitNext();
  assert.equal(waited, 12000);
  assert.deepEqual(sleeps, [12000]);
});

test("second HTTP 429 in one run sets abort: true and reset() clears count", () => {
  let clock = 1000;
  const pacer = new RateLimitPacer({
    now: () => clock,
    sleep: async (ms) => {
      clock += ms;
    },
  });

  const first = pacer.recordResponse(429, { "Retry-After": "5" });
  assert.equal(first.abort, false);

  // Even after a 200, a second 429 in the same run aborts.
  const ok = pacer.recordResponse(200, {});
  assert.equal(ok.abort, false);

  const second = pacer.recordResponse(429, { "Retry-After": "8" });
  assert.equal(second.delayMs, 10000);
  assert.equal(second.abort, true);
  assert.ok(second.error);

  pacer.reset();
  const afterReset = pacer.recordResponse(429, { "Retry-After": "3" });
  assert.equal(afterReset.delayMs, 5000);
  assert.equal(afterReset.abort, false);
  assert.equal(afterReset.error, null);
});

test("bootstrapper keeps url in activeBootstrapUrls during fetchFn and response.json() and removes it after", async () => {
  const observed = { duringFetch: null, duringJson: null, afterComplete: null };
  const expectedUrl = "https://www.pathofexile.com/api/trade2/fetch/id1?query=s1";
  activeBootstrapUrls.clear();

  const pacer = new RateLimitPacer({
    now: () => 1000,
    sleep: async () => {},
  });

  const result = await startBootstrap({
    searchId: "s1",
    label: "Test",
    league: "Standard",
    origin: "https://www.pathofexile.com",
    resultIds: ["id1"],
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/api/trade2/fetch/")) {
        observed.duringFetch = activeBootstrapUrls.has(expectedUrl);
        return {
          ok: true,
          status: 200,
          headers: {},
          json: async () => {
            observed.duringJson = activeBootstrapUrls.has(expectedUrl);
            return { result: [{ id: "id1" }] };
          },
        };
      }
      return {
        ok: true,
        status: 200,
        headers: {},
        json: async () => ({
          search_id: "s1",
          ingested: 1,
          quarantined: 0,
          model_mode: "pareto_only",
          cv_mdape: null,
        }),
      };
    },
  });

  observed.afterComplete = activeBootstrapUrls.has(expectedUrl);
  assert.equal(result.status, "completed");
  assert.equal(observed.duringFetch, true);
  assert.equal(observed.duringJson, true);
  assert.equal(observed.afterComplete, false);
  assert.equal(activeBootstrapUrls.size, 0);
});

test("bootstrapper clears activeBootstrapUrls even if response.json() throws", async () => {
  const expectedUrl = "https://www.pathofexile.com/api/trade2/fetch/id1?query=s2";
  activeBootstrapUrls.clear();

  let duringJson = null;
  const pacer = new RateLimitPacer({
    now: () => 1000,
    sleep: async () => {},
  });

  const result = await startBootstrap({
    searchId: "s2",
    label: "Test Error",
    league: "Standard",
    origin: "https://www.pathofexile.com",
    resultIds: ["id1"],
    pacer,
    fetchFn: async (url) => {
      if (url.includes("/api/trade2/fetch/")) {
        return {
          ok: true,
          status: 200,
          headers: {},
          json: async () => {
            duringJson = activeBootstrapUrls.has(expectedUrl);
            throw new SyntaxError("Malformed JSON");
          },
        };
      }
      throw new Error("Should not upload bootstrap after JSON parse failure");
    },
  });

  assert.equal(duringJson, true);
  assert.equal(result.status, "error");
  assert.equal(activeBootstrapUrls.has(expectedUrl), false);
  assert.equal(activeBootstrapUrls.size, 0);
});

test("bootstrapper sends full all_result_ids alongside capped items in upload payload", async () => {
  const allIds = Array.from({ length: 35 }, (_, i) => `id${i + 1}`);
  let uploadedPayload = null;
  activeBootstrapUrls.clear();

  const pacer = new RateLimitPacer({
    now: () => 1000,
    sleep: async () => {},
  });

  const result = await startBootstrap({
    searchId: "s3",
    label: "Cap Test",
    league: "Conquerors of Wraeclast",
    origin: "https://www.pathofexile.com",
    resultIds: [...allIds, "", null],
    maxItems: 10,
    pacer,
    fetchFn: async (url, init) => {
      if (url.includes("/api/trade2/fetch/")) {
        const fetchedIds = url.split("/api/trade2/fetch/")[1].split("?")[0].split(",");
        return {
          ok: true,
          status: 200,
          headers: {},
          json: async () => ({
            result: fetchedIds.map((id) => ({ id })),
          }),
        };
      }
      if (url.includes("/api/watchlists/bootstrap")) {
        uploadedPayload = JSON.parse(init.body);
        return {
          ok: true,
          status: 200,
          headers: {},
          json: async () => ({
            search_id: "s3",
            ingested: uploadedPayload.items.length,
            quarantined: 0,
            model_mode: "pareto_only",
            cv_mdape: null,
          }),
        };
      }
      throw new Error(`Unexpected URL: ${url}`);
    },
  });

  assert.equal(result.status, "completed");
  assert.ok(uploadedPayload);
  assert.equal(uploadedPayload.items.length, 10);
  assert.deepEqual(
    uploadedPayload.items.map((item) => item.id),
    allIds.slice(0, 10)
  );
  assert.equal(uploadedPayload.all_result_ids.length, 35);
  assert.deepEqual(uploadedPayload.all_result_ids, allIds);
});

test("background URL patterns handle apex, www, locale subdomains, and /live distinction", () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const { fileURLToPath } = require("node:url");
  const testDir = path.dirname(fileURLToPath(import.meta.url));
  const bgSource = fs.readFileSync(path.join(testDir, "..", "background.js"), "utf8");
  const tabMatch = bgSource.match(/const SEARCH_TAB_RE = (\/.*\/i);/);
  const apiMatch = bgSource.match(/const SEARCH_API_RE = (\/.*\/i);/);
  assert.ok(tabMatch && apiMatch, "background.js regexes not found");

  const searchTabRe = eval(tabMatch[1]);
  const searchApiRe = eval(apiMatch[1]);

  const cases = [
    ["https://www.pathofexile.com/trade2/search/poe2/Conquerors%20of%20Wraeclast/EB3jnpzzt5", "Conquerors%20of%20Wraeclast", "EB3jnpzzt5"],
    ["https://pathofexile.com/trade2/search/poe2/Standard/AbC123", "Standard", "AbC123"],
    ["https://br.pathofexile.com/trade2/search/poe2/Standard/XyZ987", "Standard", "XyZ987"],
    ["https://www.pathofexile.com/trade2/search/poe2/Standard/AbC123/live", "Standard", "AbC123"],
  ];
  for (const [url, expLeague, expId] of cases) {
    const m = url.match(searchTabRe);
    assert.ok(m, `Expected SEARCH_TAB_RE to match ${url}`);
    assert.equal(m[1], expLeague);
    assert.equal(m[2], expId);
  }

  for (const apiUrl of [
    "https://www.pathofexile.com/api/trade2/search/poe2/Conquerors%20of%20Wraeclast",
    "https://pathofexile.com/api/trade2/search/poe2/Standard/AbC123",
    "https://br.pathofexile.com/api/trade2/search/poe2/Standard",
  ]) {
    assert.ok(apiUrl.match(searchApiRe), `Expected SEARCH_API_RE to match ${apiUrl}`);
  }
  assert.ok(!bgSource.includes("directLive: true"), "directLive must never be hardcoded to true");
});
