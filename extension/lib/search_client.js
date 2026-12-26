(function (root) {
  "use strict";

  const { BACKEND_BASE_URL } = root.FloorWatchConstants;
  const {
    extractTabSearchId,
    extractSearchEndpointUrl,
    decodeGzipSearchId,
    buildPostSearchCandidates,
  } = root.FloorWatchDomains;
  const bootstrapper = root.FloorWatchBootstrapper;
  const tabState = root.FloorWatchTabState;

  const BACKEND_TIMEOUT_MS = 15000;

  const log = (level, msg, meta, searchId) => {
    const l = root.FloorWatchLogger;
    if (l && typeof l[level] === "function") l[level]("search_client", msg, meta, searchId);
  };

  function resolvePacer(pacer) {
    if (pacer) return pacer;
    const rl = root.FloorWatchRateLimit || (typeof require === "function" ? require("../ratelimit.js") : null);
    return rl && typeof rl.getSharedPacer === "function" ? rl.getSharedPacer() : null;
  }

  async function postRefreshIds(url, payload) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), BACKEND_TIMEOUT_MS);
    try {
      return await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: payload,
        signal: controller.signal,
      });
    } finally {
      clearTimeout(timer);
    }
  }

  function hasActivePenalty(headers) {
    const rl = root.FloorWatchRateLimit;
    if (!rl || typeof rl.parseRateLimitHeaders !== "function" || !headers) return false;
    try {
      const parsed = rl.parseRateLimitHeaders(headers);
      return [...(parsed.ipState || []), ...(parsed.accountState || [])].some((s) => s.activePenaltySec > 0);
    } catch (_) {
      return false;
    }
  }

  async function postTradeSearchQuery(meta, queryObj, sortObj, preferredCand, statusOut, pacer) {
    if (!meta || !meta.league || !queryObj) return null;
    const activePacer = resolvePacer(pacer);
    const postCandidates = buildPostSearchCandidates(meta, preferredCand);
    const body = JSON.stringify({ query: queryObj, sort: sortObj || { price: "asc" } });
    for (const cand of postCandidates) {
      if (activePacer && typeof activePacer.waitNext === "function") await activePacer.waitNext();
      if (bootstrapper && bootstrapper.activeBootstrapUrls) bootstrapper.activeBootstrapUrls.add(cand.url);
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 8000);
      try {
        const resp = await fetch(cand.url, {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json", Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
          body,
          signal: controller.signal,
        });
        if (activePacer && typeof activePacer.recordResponse === "function") {
          activePacer.recordResponse(resp.status, resp.headers);
        }
        if (resp.status === 429 || hasActivePenalty(resp.headers)) {
          if (statusOut) { statusOut.rateLimited = true; statusOut.status = resp.status; }
          log("warn", `Search POST stopped due to rate limit (HTTP ${resp.status})`, { url: cand.url, status: resp.status }, meta.searchId);
          return null;
        }
        if (resp.status === 400 || resp.status === 403 || resp.status === 404 || resp.status === 405 || !resp.ok) {
          log("info", `Search POST fallback after HTTP ${resp.status}`, { url: cand.url, status: resp.status }, meta.searchId);
          continue;
        }
        const json = await resp.json().catch(() => null);
        if (json && Array.isArray(json.result) && json.result.length > 0) {
          return {
            searchId: typeof json.id === "string" && json.id ? json.id : meta.searchId,
            origin: cand.origin,
            apiPrefix: cand.apiPrefix,
            searchEndpointUrl: cand.url,
            resultIds: json.result.filter((id) => typeof id === "string" && id.length > 0),
            total: typeof json.total === "number" ? json.total : json.result.length,
          };
        }
      } catch (err) {
        log("warn", "Search POST failed; trying next candidate", { url: cand.url, error: err instanceof Error ? err.message : String(err) }, meta.searchId);
        continue;
      } finally {
        clearTimeout(timer);
        if (bootstrapper && bootstrapper.activeBootstrapUrls) bootstrapper.activeBootstrapUrls.delete(cand.url);
      }
    }
    return null;
  }

  async function tryFetchSearchIds(meta, statusOut, pacer) {
    if (!meta || !meta.searchId || !meta.league) return null;
    const activePacer = resolvePacer(pacer);
    const origin = meta.origin || "https://www.pathofexile.com";
    const isPoE2Domain = origin.toLowerCase().includes("pathofexile2");
    const encodedLeague = encodeURIComponent(meta.league);
    const encodedId = encodeURIComponent(meta.searchId);

    // 1. Gzip-encoded search query ID: decode and POST the exact query JSON.
    const rawQueryId = (meta.urlSearchId && meta.urlSearchId.startsWith("H4sI")) ? meta.urlSearchId : meta.searchId;
    const decodedQuery = await decodeGzipSearchId(rawQueryId);
    if (decodedQuery) {
      if (!meta.inferredLabel) {
        const qName = (typeof decodedQuery.name === "string" && decodedQuery.name.trim()) ||
          (typeof decodedQuery.type === "string" && decodedQuery.type.trim()) || "";
        if (qName) meta.inferredLabel = meta.league ? `${qName} (${meta.league})` : qName;
      }
      const postRes = await postTradeSearchQuery(meta, decodedQuery, { price: "asc" }, null, statusOut, activePacer);
      if (postRes) return postRes;
      if (statusOut && statusOut.rateLimited) return null;
      log("info", "Search POST yielded no IDs; falling back to GET", { league: meta.league }, meta.searchId);
    }

    // 2. Fallback GET attempts for short/saved search IDs.
    const getCandidates = [
      { origin, apiPrefix: meta.apiPrefix || "/api/trade2", url: `${origin}${meta.apiPrefix || "/api/trade2"}/search/poe2/${encodedLeague}/${encodedId}` },
      { origin, apiPrefix: "/api/trade2", url: `${origin}/api/trade2/search/poe2/${encodedLeague}/${encodedId}` },
    ];
    if (isPoE2Domain) {
      getCandidates.push({ origin, apiPrefix: "/api/trade", url: `${origin}/api/trade/search/poe2/${encodedLeague}/${encodedId}` });
      getCandidates.push({ origin: "https://www.pathofexile.com", apiPrefix: "/api/trade2", url: `https://www.pathofexile.com/api/trade2/search/poe2/${encodedLeague}/${encodedId}` });
    }
    getCandidates.push({ origin, apiPrefix: "/api/trade2", url: `${origin}/api/trade2/search/${encodedLeague}/${encodedId}` });

    const seenGet = new Set();
    for (const cand of getCandidates) {
      const key = cand.url.toLowerCase();
      if (seenGet.has(key)) continue;
      seenGet.add(key);
      if (activePacer && typeof activePacer.waitNext === "function") await activePacer.waitNext();
      if (bootstrapper && bootstrapper.activeBootstrapUrls) bootstrapper.activeBootstrapUrls.add(cand.url);
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 6000);
      try {
        const resp = await fetch(cand.url, {
          credentials: "include",
          headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
          signal: controller.signal,
        });
        if (activePacer && typeof activePacer.recordResponse === "function") {
          activePacer.recordResponse(resp.status, resp.headers);
        }
        if (resp.status === 429 || hasActivePenalty(resp.headers)) {
          if (statusOut) { statusOut.rateLimited = true; statusOut.status = resp.status; }
          log("warn", `Search GET stopped due to rate limit (HTTP ${resp.status})`, { url: cand.url, status: resp.status }, meta.searchId);
          return null;
        }
        if (resp.status === 400 || resp.status === 403 || resp.status === 404 || resp.status === 405 || !resp.ok) {
          log("info", `Search GET fallback after HTTP ${resp.status}`, { url: cand.url, status: resp.status }, meta.searchId);
          continue;
        }
        const json = await resp.json().catch(() => null);
        if (json && Array.isArray(json.result) && json.result.length > 0) {
          return {
            searchId: typeof json.id === "string" && json.id ? json.id : meta.searchId,
            origin: cand.origin,
            apiPrefix: cand.apiPrefix,
            searchEndpointUrl: extractSearchEndpointUrl(cand.url, meta.searchId),
            resultIds: json.result.filter((id) => typeof id === "string" && id.length > 0),
            total: typeof json.total === "number" ? json.total : json.result.length,
          };
        }
      } catch (err) {
        log("warn", "Search GET failed; trying next candidate", { url: cand.url, error: err instanceof Error ? err.message : String(err) }, meta.searchId);
        continue;
      } finally {
        clearTimeout(timer);
        if (bootstrapper && bootstrapper.activeBootstrapUrls) bootstrapper.activeBootstrapUrls.delete(cand.url);
      }
    }
    return null;
  }

  async function handleRefreshSoldIds(message) {
    await tabState.loadCacheFromSession();
    const searchId = message.searchId;
    let meta =
      (searchId && tabState.searchCache.get(searchId)) ||
      (typeof message.tabId === "number" ? tabState.tabSearches.get(message.tabId) : null);
    if (!meta) {
      const resolved = await tabState.resolveTabState(message.tabId);
      if (resolved.search) {
        meta = tabState.synthesizeMeta({
          searchId: resolved.search.searchId,
          urlSearchId: extractTabSearchId(resolved.tabUrl),
          league: resolved.search.league,
          origin: resolved.search.origin,
          apiPrefix: resolved.search.apiPrefix || "/api/trade2",
          searchEndpointUrl: resolved.search.searchEndpointUrl || "",
          searchUrl: resolved.search.searchUrl,
          directLive: resolved.search.directLive,
        });
      }
    }
    if (!meta) {
      log("warn", "refresh-ids skipped: no active search", { tabId: message.tabId }, searchId);
      return { ok: false, error: "No active trade search found." };
    }
    const statusOut = { rateLimited: false, status: 0 };
    const fetched = await tryFetchSearchIds(meta, statusOut);
    if (!fetched || !Array.isArray(fetched.resultIds)) {
      if (statusOut.rateLimited) {
        log("warn", "refresh-ids halted on HTTP 429 / penalty", { status: statusOut.status }, meta.searchId);
        return { ok: false, rateLimited: true, status: statusOut.status || 429, error: "Rate limited (HTTP 429) by trade API." };
      }
      log("warn", "refresh-ids failed to fetch listing IDs", { tabId: message.tabId }, meta.searchId);
      return { ok: false, error: "Could not fetch current listing IDs from trade API." };
    }
    if (fetched.resultIds.length === 0 && typeof fetched.total === "number" && fetched.total > 0) {
      log("warn", "refresh-ids aborted on empty listing window", { total: fetched.total }, meta.searchId);
      return { ok: false, error: "Trade API returned an empty listing window; aborting sold refresh." };
    }
    const payload = JSON.stringify({
      all_result_ids: fetched.resultIds,
      result_total: typeof fetched.total === "number" ? fetched.total : null,
    });
    let targetId = meta.searchId;
    let resp;
    try {
      resp = await postRefreshIds(
        `${BACKEND_BASE_URL}/api/watchlists/${encodeURIComponent(targetId)}/refresh-ids`,
        payload
      );
      if (resp.status === 404 && fetched.searchId && fetched.searchId !== targetId) {
        targetId = fetched.searchId;
        resp = await postRefreshIds(
          `${BACKEND_BASE_URL}/api/watchlists/${encodeURIComponent(targetId)}/refresh-ids`,
          payload
        );
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      log("warn", `refresh-ids backend request failed: ${msg}`, { error: msg }, targetId);
      return { ok: false, error: `Backend request failed: ${msg}` };
    }
    if (!resp.ok) {
      log("warn", `refresh-ids backend HTTP ${resp.status}`, { status: resp.status }, targetId);
      return { ok: false, error: `Backend returned HTTP ${resp.status} (bootstrap this watchlist first).` };
    }
    const data = await resp.json();
    log("info", "refresh-ids completed", { markedGone: data.marked_gone, estimatedSold: data.estimated_sold }, targetId);
    return { ok: true, marked_gone: data.marked_gone, estimated_sold: data.estimated_sold };
  }

  const api = { postTradeSearchQuery, tryFetchSearchIds, handleRefreshSoldIds };
  root.FloorWatchSearchClient = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
