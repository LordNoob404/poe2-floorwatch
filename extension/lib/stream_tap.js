(function (root) {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : typeof chrome !== "undefined" ? chrome : null;
  const { BACKEND_BASE_URL, TRADE_API_URLS, MAX_CAPTURE_BYTES } = root.FloorWatchConstants;
  const {
    SEARCH_API_RE, FETCH_API_RE, SEARCH_TAB_RE, decodeLeague,
    isLiveTabUrl, extractTabSearchId, fallbackSearchUrl, extractSearchEndpointUrl,
  } = root.FloorWatchDomains;
  const bootstrapper = root.FloorWatchBootstrapper;
  const tabState = root.FloorWatchTabState;
  const decoder = new TextDecoder("utf-8");

  const getLogger = () => root.FloorWatchLogger || null;
  const getMonitor = () => root.FloorWatchLiveMonitor || null;
  const log = (level, msg, meta, searchId) => {
    const l = getLogger();
    if (l && typeof l[level] === "function") l[level]("stream_tap", msg, meta, searchId);
  };
  const RATE_LIMIT_HEADERS = ["X-Rate-Limit-Ip-State", "X-Rate-Limit-Account-State", "Retry-After"];

  function generateBatchId(nowMs, randFn) {
    const ts = (typeof nowMs === "number" && Number.isFinite(nowMs) ? Math.floor(nowMs) : Date.now()).toString(36);
    const r = typeof randFn === "function" ? randFn() : Math.random();
    const rand4 = Math.floor(Math.max(0, Math.min(0.999999, Number(r) || 0)) * 1679616).toString(36).padStart(4, "0").slice(-4);
    return `b_${ts}_${rand4}`;
  }

  function readHeaderValue(headers, targetName) {
    if (!headers) return null;
    const lower = targetName.toLowerCase();
    if (typeof headers.get === "function") return headers.get(targetName) ?? headers.get(lower) ?? null;
    if (Array.isArray(headers)) return (headers.find((h) => h && typeof h.name === "string" && h.name.toLowerCase() === lower) || {}).value ?? null;
    if (typeof headers === "object") {
      const k = Object.keys(headers).find((key) => key.toLowerCase() === lower);
      return k !== undefined ? (headers[k] ?? null) : null;
    }
    return null;
  }

  function extractRateLimitHeaderSnapshot(headers) {
    const out = {};
    for (const name of RATE_LIMIT_HEADERS) {
      const raw = readHeaderValue(headers, name);
      if (raw == null) continue;
      const clean = String(raw).replace(/[\r\n]+/g, " ").trim().slice(0, 128);
      if (clean) out[name] = clean;
    }
    return out;
  }

  function logTradeResponseError(details) {
    if (!details || typeof details.statusCode !== "number" || (details.statusCode >= 200 && details.statusCode < 300)) return null;
    const status = details.statusCode;
    const rateLimit = extractRateLimitHeaderSnapshot(details.responseHeaders || details.headers);
    const meta = Object.keys(rateLimit).length > 0 ? { status, rateLimit } : { status };
    log(status >= 500 ? "error" : "warn", `Trade API HTTP ${status}`, meta);
    return meta;
  }

  function mergeChunks(chunks) {
    let total = 0;
    for (const c of chunks) total += c.byteLength;
    const merged = new Uint8Array(total);
    for (let offset = 0, i = 0; i < chunks.length; i += 1) { merged.set(chunks[i], offset); offset += chunks[i].byteLength; }
    return merged;
  }

  async function handleSearchResponse(details, json) {
    if (!json || typeof json !== "object" || typeof json.id !== "string" || !Array.isArray(json.result)) return;

    const urlObj = new URL(details.url);
    const match = details.url.match(SEARCH_API_RE);
    const apiPrefix = match && match[1] ? match[1].toLowerCase() : "/api/trade2";
    const league = match ? decodeLeague(match[2]) : "";
    const tab = await tabState.safeGetTab(details.tabId);
    const tabUrl = (tab && tab.url) || "";
    const urlSearchId = extractTabSearchId(tabUrl);
    const searchUrl = tabUrl || fallbackSearchUrl(urlObj.origin, league, json.id);
    const prev = tabState.searchCache.get(json.id) || (urlSearchId ? tabState.searchCache.get(urlSearchId) : null);

    const searchEndpointUrl = extractSearchEndpointUrl(details.url, json.id);
    const meta = {
      searchId: json.id,
      urlSearchId: urlSearchId || (prev && prev.urlSearchId) || "",
      league,
      origin: urlObj.origin,
      apiPrefix,
      searchEndpointUrl: searchEndpointUrl || (prev && prev.searchEndpointUrl) || "",
      searchUrl,
      resultIds: json.result.filter((id) => typeof id === "string" && id.length > 0),
      total: typeof json.total === "number" ? json.total : json.result.length,
      directLive: false,
      inferredLabel: (prev && prev.inferredLabel) || "",
      unbootstrapped: Boolean(prev && prev.unbootstrapped),
      updatedAt: new Date().toISOString(),
    };

    tabState.searchCache.set(meta.searchId, meta);
    if (meta.urlSearchId && meta.urlSearchId !== meta.searchId) tabState.searchCache.set(meta.urlSearchId, meta);
    if (typeof details.tabId === "number" && details.tabId >= 0) tabState.tabSearches.set(details.tabId, meta);
    await tabState.saveCacheToSession();
    log("info", "Captured trade search IDs", { league, count: meta.resultIds.length, total: meta.total }, meta.searchId);
  }

  const PASSIVE_INGEST_TIMEOUT_MS = 4000;

  async function tryPassiveIngest({ searchId, league, searchUrl, items, batchId }) {
    const corrId = batchId || generateBatchId();
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), PASSIVE_INGEST_TIMEOUT_MS);
    try {
      const harvestResp = await fetch(`${BACKEND_BASE_URL}/api/listings/passive-ingest`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ search_id: searchId, league, search_url: searchUrl, items }),
        signal: controller.signal,
      });
      const lm = getMonitor();
      if (lm) lm.setBackendOnline(true);
      if (!harvestResp.ok) {
        const rateLimit = extractRateLimitHeaderSnapshot(harvestResp.headers);
        const meta = { batchId: corrId, status: harvestResp.status, items: items.length };
        if (Object.keys(rateLimit).length > 0) meta.rateLimit = rateLimit;
        log("warn", `Passive ingest returned HTTP ${harvestResp.status}`, meta, searchId);
        return true;
      }
      const hData = await harvestResp.json().catch(() => null);
      const ready = Boolean(hData && (hData.auto_trained || hData.model_mode === "dual"));
      log("info", "Passive ingest after 404", { batchId: corrId, items: items.length, harvested: hData ? hData.harvested : 0, autoTrained: Boolean(hData && hData.auto_trained), ready }, searchId);
      return !ready;
    } catch (err) {
      const lm = getMonitor();
      if (lm) lm.setBackendOnline(false);
      log("warn", "Passive ingest network error", { batchId: corrId, error: err instanceof Error ? err.message : String(err) }, searchId);
      return true;
    } finally {
      clearTimeout(timeoutId);
    }
  }

  async function handleFetchResponse(details, json) {
    if (bootstrapper && bootstrapper.activeBootstrapUrls.has(details.url)) return;
    if (!json || typeof json !== "object" || !Array.isArray(json.result) || json.result.length === 0) return;

    const urlObj = new URL(details.url);
    const fetchMatch = details.url.match(FETCH_API_RE);
    const apiPrefix = fetchMatch && fetchMatch[1] ? fetchMatch[1].toLowerCase() : "/api/trade2";
    const searchId = urlObj.searchParams.get("query");
    if (!searchId) return;

    if (tabState.searchCache.size === 0) await tabState.loadCacheFromSession();

    const tab = await tabState.safeGetTab(details.tabId);
    const tabUrl = (tab && tab.url) || "";
    const isLive = isLiveTabUrl(tabUrl);
    const urlSearchId = extractTabSearchId(tabUrl);
    const existing = tabState.searchCache.get(searchId) || (urlSearchId ? tabState.searchCache.get(urlSearchId) : null);
    const hasRealCachedById = Boolean(existing && Array.isArray(existing.resultIds) && existing.resultIds.length > 0);
    let meta = existing || null;
    if (!meta && typeof details.tabId === "number" && details.tabId >= 0) {
      const tabMeta = tabState.tabSearches.get(details.tabId);
      if (tabMeta && (tabMeta.searchId === searchId || (urlSearchId && tabMeta.urlSearchId === urlSearchId))) meta = tabMeta;
    }

    let league = (meta && meta.league) || "";
    if (!league && tabUrl) {
      const tabMatch = tabUrl.match(SEARCH_TAB_RE);
      if (tabMatch) league = decodeLeague(tabMatch[1]);
    }

    const searchUrl = tabUrl || (meta && meta.searchUrl) || fallbackSearchUrl(urlObj.origin, league, searchId);
    let cacheDirty = false;
    if (!meta) {
      meta = tabState.synthesizeMeta({ searchId, urlSearchId, league, origin: urlObj.origin, apiPrefix, searchUrl, directLive: isLive });
      tabState.searchCache.set(searchId, meta);
      if (urlSearchId && urlSearchId !== searchId) tabState.searchCache.set(urlSearchId, meta);
      if (typeof details.tabId === "number" && details.tabId >= 0) tabState.tabSearches.set(details.tabId, meta);
      cacheDirty = true;
    } else if (!hasRealCachedById && !meta.apiPrefix) {
      meta.apiPrefix = apiPrefix;
      cacheDirty = true;
    }

    const inferredLabel = tabState.inferLabelFromItems(json.result, league);
    if (inferredLabel && !meta.inferredLabel) {
      meta.inferredLabel = inferredLabel;
      meta.updatedAt = new Date().toISOString();
      tabState.searchCache.set(searchId, meta);
      if (typeof details.tabId === "number" && details.tabId >= 0) tabState.tabSearches.set(details.tabId, meta);
      cacheDirty = true;
    }

    const lm = getMonitor();
    if (isLive && lm && typeof details.tabId === "number" && details.tabId >= 0) {
      lm.recordLiveTab(details.tabId, searchId, tabUrl);
    }

    const source = isLive ? "live" : "passive";
    const batchId = generateBatchId();
    const endpointUrl = `${BACKEND_BASE_URL}/api/watchlists/${encodeURIComponent(searchId)}/live-hit`;
    const reqBody = JSON.stringify({ league, search_url: searchUrl, source, items: json.result });
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 4000);
    let payload;
    try {
      const response = await fetch(endpointUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: reqBody,
        signal: controller.signal,
      });
      if (lm) lm.setBackendOnline(true);

      if (response.status === 404) {
        if (source === "passive") {
          meta.unbootstrapped = await tryPassiveIngest({ searchId, league, searchUrl, items: json.result, batchId });
        } else {
          meta.unbootstrapped = true;
          meta.updatedAt = new Date().toISOString();
          log("warn", "Live hit 404 (unbootstrapped watchlist)", { batchId, items: json.result.length }, searchId);
        }
        tabState.updateUnbootstrappedBadge(details.tabId, meta.unbootstrapped);
        tabState.searchCache.set(searchId, meta);
        if (typeof details.tabId === "number" && details.tabId >= 0) tabState.tabSearches.set(details.tabId, meta);
        await tabState.saveCacheToSession();
        return;
      }

      if (!response.ok) {
        const msg = `Backend live-hit returned HTTP ${response.status}`;
        const rateLimit = extractRateLimitHeaderSnapshot(response.headers);
        const errMeta = { batchId, status: response.status, source, items: json.result.length };
        if (Object.keys(rateLimit).length > 0) errMeta.rateLimit = rateLimit;
        log(response.status >= 500 ? "error" : "warn", msg, errMeta, searchId);
        if (lm) {
          if (isLive) lm.recordError(details.tabId, searchId, msg, response.status);
          if (response.status >= 500) lm.enqueueRetry({ searchId, url: endpointUrl, body: reqBody, tabId: details.tabId, source, batchId });
        }
        if (cacheDirty) await tabState.saveCacheToSession();
        return;
      }

      if (meta.unbootstrapped) {
        meta.unbootstrapped = false;
        meta.updatedAt = new Date().toISOString();
        tabState.searchCache.set(searchId, meta);
        if (typeof details.tabId === "number" && details.tabId >= 0) tabState.tabSearches.set(details.tabId, meta);
        cacheDirty = true;
      }
      tabState.updateUnbootstrappedBadge(details.tabId, false);
      payload = await response.json();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      log("error", "Backend live-hit network failure; queued retry", { batchId, error: msg, source, items: json.result.length }, searchId);
      if (lm) {
        lm.setBackendOnline(false);
        if (isLive) lm.recordError(details.tabId, searchId, msg, 0);
        lm.enqueueRetry({ searchId, url: endpointUrl, body: reqBody, tabId: details.tabId, source, batchId });
      }
      if (cacheDirty) await tabState.saveCacheToSession();
      return;
    } finally {
      clearTimeout(timeoutId);
    }

    if (cacheDirty) await tabState.saveCacheToSession();
    const results = payload && Array.isArray(payload.results) ? payload.results : [];
    if (isLive && lm) lm.recordCapture(details.tabId, searchId, json.result.length, tabUrl);
    log("info", `Scored ${source} fetch capture`, { batchId, source, items: json.result.length, scored: results.length }, searchId);
    if (results.length > 0 && typeof details.tabId === "number" && details.tabId >= 0 && ext && ext.tabs) {
      ext.tabs.sendMessage(details.tabId, { type: "SCORE_BADGES", results }).catch(() => {});
    }
  }

  async function handleCapturedBody(details, chunks) {
    const text = decoder.decode(mergeChunks(chunks));
    if (!text) return;
    let json;
    try { json = JSON.parse(text); } catch (_) { return; }
    if (SEARCH_API_RE.test(details.url)) await handleSearchResponse(details, json);
    else if (FETCH_API_RE.test(details.url)) await handleFetchResponse(details, json);
  }

  function installStreamTap() {
    if (!ext || !ext.webRequest || !ext.webRequest.onBeforeRequest || typeof ext.webRequest.filterResponseData !== "function") {
      return false;
    }
    ext.webRequest.onBeforeRequest.addListener(
      (details) => {
        if (bootstrapper && bootstrapper.activeBootstrapUrls.has(details.url)) return;
        let filter;
        try { filter = ext.webRequest.filterResponseData(details.requestId); } catch (_) { return; }

        const chunks = [];
        let totalBytes = 0;
        let copyFailed = false;

        filter.ondata = (event) => {
          // Zero-blocking pass-through: write downstream immediately before copying.
          filter.write(event.data);
          if (!copyFailed) {
            try {
              if (totalBytes + event.data.byteLength > MAX_CAPTURE_BYTES) {
                copyFailed = true;
                chunks.length = 0;
                return;
              }
              const copy = new Uint8Array(event.data.slice(0));
              totalBytes += copy.byteLength;
              chunks.push(copy);
            } catch (_) {
              copyFailed = true;
              chunks.length = 0;
            }
          }
        };

        filter.onstop = () => {
          try { filter.close(); } catch (_) {}
          if (!copyFailed && chunks.length > 0) handleCapturedBody(details, chunks).catch(() => {});
        };

        filter.onerror = () => {
          try { filter.disconnect(); } catch (_) {}
        };
      },
      { urls: TRADE_API_URLS },
      ["blocking"]
    );
    if (ext.webRequest.onHeadersReceived) {
      ext.webRequest.onHeadersReceived.addListener(
        (details) => { if (details && typeof details.statusCode === "number" && (details.statusCode === 429 || details.statusCode < 200 || details.statusCode >= 300)) logTradeResponseError(details); },
        { urls: TRADE_API_URLS },
        ["responseHeaders"]
      );
    }
    return true;
  }

  const api = {
    mergeChunks, generateBatchId, extractRateLimitHeaderSnapshot, logTradeResponseError,
    tryPassiveIngest, handleSearchResponse, handleFetchResponse, handleCapturedBody, installStreamTap,
  };
  root.FloorWatchStreamTap = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
