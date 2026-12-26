(function (root) {
  "use strict";

  const { BACKEND_BASE_URL, CHUNK_SIZE } = root.FloorWatchConstants || require("./constants.js");
  const { normalizeOrigin, normalizeApiPrefix, groupEntriesByQuery } =
    root.FloorWatchBootstrapUtils || require("./bootstrap_utils.js");

  const DEFAULT_LIMIT = 40;
  const MAX_LIMIT = 200;
  const BACKEND_TIMEOUT_MS = 15000;

  const resolveRateLimit = () => root.FloorWatchRateLimit || (typeof require === "function" ? require("../ratelimit.js") : null);
  function resolveActiveUrls() {
    const boot = root.FloorWatchBootstrapper || (typeof require === "function" ? require("../bootstrapper.js") : null);
    return boot && boot.activeBootstrapUrls ? boot.activeBootstrapUrls : null;
  }

  function clampLimit(limit) {
    const n = Number(limit);
    return Number.isFinite(n) && n > 0 ? Math.max(1, Math.min(MAX_LIMIT, Math.floor(n))) : DEFAULT_LIMIT;
  }

  function buildPresentRecord(id, item) {
    const record = { listing_id: id, status: "present" };
    const price = item && item.listing && item.listing.price;
    if (price && typeof price === "object") {
      const amount = typeof price.amount === "number" ? price.amount
        : (typeof price.amount === "string" && price.amount.trim() !== "" ? Number(price.amount) : NaN);
      if (Number.isFinite(amount)) record.price_amount = amount;
      if (typeof price.currency === "string" && price.currency.trim()) record.price_currency = price.currency.trim();
    }
    return record;
  }

  function classifyChunkResults(chunkIds, jsonResult) {
    const byId = new Map();
    for (const item of jsonResult) {
      if (item && typeof item === "object" && typeof item.id === "string" && item.id) byId.set(item.id, item);
    }
    return chunkIds.map((id) => (byId.has(id) ? buildPresentRecord(id, byId.get(id)) : { listing_id: id, status: "gone" }));
  }

  function buildEntries(candidates, defaultSearchId) {
    const entries = [], seen = new Set();
    for (const cand of candidates) {
      const id = cand && typeof cand.listing_id === "string" ? cand.listing_id.trim() : "";
      if (!id || seen.has(id)) continue;
      seen.add(id);
      const qid = cand && typeof cand.query_id === "string" && cand.query_id.trim() ? cand.query_id.trim() : defaultSearchId;
      entries.push({ id, queryId: qid });
    }
    return entries;
  }

  async function fetchBackendJson(doFetch, url, options) {
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), BACKEND_TIMEOUT_MS) : null;
    try {
      const resp = await doFetch(url, controller ? { ...options, signal: controller.signal } : options);
      if (!resp || !resp.ok) {
        const status = resp ? resp.status : 0;
        let detail = `HTTP ${status}`;
        try {
          const text = resp && typeof resp.text === "function" ? await resp.text() : "";
          if (text) detail = `${detail}: ${text.slice(0, 200)}`;
        } catch (_) {}
        return { ok: false, status, error: detail };
      }
      return { ok: true, status: resp.status, data: await resp.json() };
    } finally {
      if (timer !== null) clearTimeout(timer);
    }
  }

  async function verifySoldListings({
    searchId, origin, apiPrefix = "/api/trade2", limit = DEFAULT_LIMIT, fetchFn, pacer, logger,
  } = {}) {
    const activeLogger = logger || root.FloorWatchLogger || null;
    const log = (level, msg, meta) => {
      if (activeLogger && typeof activeLogger[level] === "function") activeLogger[level]("sold", msg, meta, searchId || null);
    };

    if (!searchId || typeof searchId !== "string") return { ok: false, error: "Missing searchId for sold verification." };
    const doFetch = fetchFn || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    if (!doFetch) return { ok: false, error: "No fetch implementation available." };
    const rl = resolveRateLimit();
    const activePacer =
      pacer ||
      (rl && typeof rl.getSharedPacer === "function"
        ? rl.getSharedPacer()
        : (rl && typeof rl.RateLimitPacer === "function" ? new rl.RateLimitPacer() : null));
    if (!activePacer) return { ok: false, error: "RateLimitPacer unavailable." };
    if (typeof activePacer.resetRunCounters === "function") activePacer.resetRunCounters();
    else if (typeof activePacer.reset === "function") activePacer.reset();

    const safeLimit = clampLimit(limit);
    const safeOrigin = normalizeOrigin(origin);
    let activePrefix = normalizeApiPrefix(apiPrefix);
    let triedAlternatePrefix = false;
    const encodedSearchId = encodeURIComponent(searchId);
    const activeUrls = resolveActiveUrls();

    try {
      log("info", `Starting sold verification (limit=${safeLimit})`, { limit: safeLimit });
      const candRes = await fetchBackendJson(
        doFetch,
        `${BACKEND_BASE_URL}/api/watchlists/${encodedSearchId}/verify-candidates?limit=${safeLimit}`,
        { method: "GET", headers: { Accept: "application/json" } }
      );
      if (!candRes.ok) {
        const msg = `Failed to load verify candidates (${candRes.error}).`;
        log("warn", msg, { status: candRes.status });
        return { ok: false, error: msg };
      }

      const rawCandidates = Array.isArray(candRes.data && candRes.data.candidates) ? candRes.data.candidates : [];
      const entries = buildEntries(rawCandidates, searchId);
      if (entries.length === 0) {
        log("info", "No verify candidates to check", { checked: 0 });
        return { ok: true, checked: 0, verified_present: 0, verified_gone: 0, high_confidence_sold: 0, repriced: 0 };
      }

      const chunks = groupEntriesByQuery(entries, CHUNK_SIZE);
      const results = [];

      for (let i = 0; i < chunks.length; i += 1) {
        const chunk = chunks[i];
        const chunkQueryId = chunk.queryId || searchId;
        let url = `${safeOrigin}${activePrefix}/fetch/${chunk.ids.join(",")}?query=${encodeURIComponent(chunkQueryId)}`;

        await activePacer.waitNext();

        let retried429 = false;
        let chunkDone = false;
        while (!chunkDone) {
          const fetchUrl = url;
          let response, pace, json = null, retry429 = false, retryFallback = false;

          if (activeUrls) activeUrls.add(fetchUrl);
          try {
            response = await doFetch(fetchUrl, { credentials: "include" });
            pace = activePacer.recordResponse(response.status, response.headers);

            if (response.status === 429) {
              if (pace.abort || retried429) {
                const msg = pace.error || "Aborted after repeated HTTP 429 responses.";
                log("warn", msg, { batch: i + 1, chunks: chunks.length, status: 429 });
                return { ok: false, rateLimited: true, error: msg };
              }
              retry429 = true;
            } else if (response.status === 404 && i === 0 && !triedAlternatePrefix) {
              triedAlternatePrefix = true;
              activePrefix = activePrefix === "/api/trade2" ? "/api/trade" : "/api/trade2";
              url = `${safeOrigin}${activePrefix}/fetch/${chunk.ids.join(",")}?query=${encodeURIComponent(chunkQueryId)}`;
              retryFallback = true;
            } else if (!response.ok) {
              const msg = `Trade fetch failed with HTTP ${response.status} on batch ${i + 1}/${chunks.length}.`;
              log("warn", msg, { batch: i + 1, status: response.status });
              return { ok: false, error: msg };
            } else {
              json = await response.json();
            }
          } finally {
            if (activeUrls) activeUrls.delete(fetchUrl);
          }

          if (retryFallback) {
            log("info", `HTTP 404 on batch 1; retrying with ${activePrefix}`, { apiPrefix: activePrefix });
            continue;
          }
          if (retry429) {
            retried429 = true;
            log("warn", `HTTP 429 on batch ${i + 1}/${chunks.length}; backing off ${pace.delayMs}ms`, { delayMs: pace.delayMs, batch: i + 1 });
            await activePacer.waitNext();
            continue;
          }
          if (!json || typeof json !== "object" || !Array.isArray(json.result)) {
            const msg = `Unexpected trade fetch payload on batch ${i + 1}/${chunks.length} (missing result array).`;
            log("warn", msg, { batch: i + 1 });
            return { ok: false, error: msg };
          }
          results.push(...classifyChunkResults(chunk.ids, json.result));
          chunkDone = true;
        }
      }

      const postRes = await fetchBackendJson(
        doFetch,
        `${BACKEND_BASE_URL}/api/watchlists/${encodedSearchId}/verify-sold`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ results }) }
      );
      if (!postRes.ok) {
        const msg = `Failed to submit sold verification (${postRes.error}).`;
        log("warn", msg, { status: postRes.status });
        return { ok: false, error: msg };
      }

      const data = postRes.data || {};
      const summary = {
        ok: true,
        checked: results.length,
        verified_present: Number(data.verified_present || 0),
        verified_gone: Number(data.verified_gone || 0),
        high_confidence_sold: Number(data.high_confidence_sold || 0),
        repriced: Number(data.repriced || 0),
      };
      log("info", "Sold verification completed", summary);
      return summary;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      log("error", `Sold verification error: ${msg}`, { error: msg });
      return { ok: false, error: msg };
    }
  }

  const api = { verifySoldListings, buildPresentRecord, classifyChunkResults };
  root.FloorWatchSoldVerifier = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);