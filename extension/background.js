(function () {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : chrome;
  const BACKEND_BASE_URL = "http://127.0.0.1:8787";
  const TRADE_API_URLS = [
    "https://www.pathofexile.com/api/trade2/search/*",
    "https://www.pathofexile.com/api/trade2/fetch/*",
    "https://www.pathofexile2.com/api/trade2/search/*",
    "https://www.pathofexile2.com/api/trade2/fetch/*",
  ];

  const SEARCH_API_RE = /^https:\/\/www\.pathofexile2?\.com\/api\/trade2\/search\/(?:poe2\/)?([^/?#]+)/i;
  const SEARCH_TAB_RE = /^https:\/\/www\.pathofexile2?\.com\/trade2?\/search\/(?:poe2\/)?([^/?#]+)(?:\/([^/?#]+))?/i;

  const bootstrapper = globalThis.FloorWatchBootstrapper;
  const tabSearches = new Map();
  const searchCache = new Map();
  const decoder = new TextDecoder("utf-8");

  function hasSessionStorage() {
    return Boolean(ext && ext.storage && ext.storage.session);
  }

  async function saveCacheToSession() {
    if (!hasSessionStorage()) {
      return;
    }
    try {
      const tabsObj = {};
      for (const [tabId, meta] of tabSearches.entries()) {
        tabsObj[String(tabId)] = meta;
      }
      const searchesObj = {};
      for (const [searchId, meta] of searchCache.entries()) {
        searchesObj[searchId] = meta;
      }
      await ext.storage.session.set({
        floorwatch_tab_searches: tabsObj,
        floorwatch_search_cache: searchesObj,
      });
    } catch (_) {
      // Session storage is best-effort.
    }
  }

  async function loadCacheFromSession() {
    if (!hasSessionStorage()) {
      return;
    }
    try {
      const data = await ext.storage.session.get([
        "floorwatch_tab_searches",
        "floorwatch_search_cache",
      ]);
      if (data.floorwatch_tab_searches && typeof data.floorwatch_tab_searches === "object") {
        for (const [key, val] of Object.entries(data.floorwatch_tab_searches)) {
          const tabId = Number(key);
          if (Number.isFinite(tabId) && val && val.searchId && !tabSearches.has(tabId)) {
            tabSearches.set(tabId, val);
          }
        }
      }
      if (data.floorwatch_search_cache && typeof data.floorwatch_search_cache === "object") {
        for (const [searchId, val] of Object.entries(data.floorwatch_search_cache)) {
          if (val && val.searchId && !searchCache.has(searchId)) {
            searchCache.set(searchId, val);
          }
        }
      }
    } catch (_) {}
  }

  function decodeLeague(rawLeague) {
    if (!rawLeague) {
      return "";
    }
    try {
      return decodeURIComponent(rawLeague);
    } catch (_) {
      return rawLeague;
    }
  }

  function mergeChunks(chunks) {
    let totalLength = 0;
    for (const chunk of chunks) {
      totalLength += chunk.byteLength;
    }
    const merged = new Uint8Array(totalLength);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return merged;
  }

  async function safeGetTab(tabId) {
    if (typeof tabId !== "number" || tabId < 0) {
      return null;
    }
    try {
      return await ext.tabs.get(tabId);
    } catch (_) {
      return null;
    }
  }

  function isLiveTabUrl(tabUrl) {
    if (typeof tabUrl !== "string" || !tabUrl) {
      return false;
    }
    try {
      const parsed = new URL(tabUrl);
      const cleanPath = parsed.pathname.replace(/\/+$/, "");
      return cleanPath.endsWith("/live");
    } catch (_) {
      return false;
    }
  }

  async function handleSearchResponse(details, json) {
    if (!json || typeof json !== "object" || typeof json.id !== "string" || !Array.isArray(json.result)) {
      return;
    }

    const urlObj = new URL(details.url);
    const match = details.url.match(SEARCH_API_RE);
    const league = match ? decodeLeague(match[1]) : "";
    const tab = await safeGetTab(details.tabId);
    const searchUrl =
      (tab && tab.url) ||
      `${urlObj.origin}/trade2/search/poe2/${encodeURIComponent(league)}/${encodeURIComponent(json.id)}`;

    const meta = {
      searchId: json.id,
      league,
      origin: urlObj.origin,
      searchUrl,
      resultIds: json.result.filter((id) => typeof id === "string" && id.length > 0),
      total: typeof json.total === "number" ? json.total : json.result.length,
      updatedAt: new Date().toISOString(),
    };

    searchCache.set(meta.searchId, meta);
    if (typeof details.tabId === "number" && details.tabId >= 0) {
      tabSearches.set(details.tabId, meta);
    }
    await saveCacheToSession();
  }

  async function handleFetchResponse(details, json) {
    if (bootstrapper && bootstrapper.activeBootstrapUrls.has(details.url)) {
      return;
    }
    if (!json || typeof json !== "object" || !Array.isArray(json.result) || json.result.length === 0) {
      return;
    }

    const urlObj = new URL(details.url);
    const searchId = urlObj.searchParams.get("query");
    if (!searchId) {
      return;
    }

    if (searchCache.size === 0) {
      await loadCacheFromSession();
    }

    const tab = await safeGetTab(details.tabId);
    const tabUrl = (tab && tab.url) || "";
    const cached =
      searchCache.get(searchId) ||
      (typeof details.tabId === "number" && details.tabId >= 0 ? tabSearches.get(details.tabId) : null) ||
      null;

    let league = (cached && cached.league) || "";
    if (!league && tabUrl) {
      const tabMatch = tabUrl.match(SEARCH_TAB_RE);
      if (tabMatch) {
        league = decodeLeague(tabMatch[1]);
      }
    }

    const searchUrl =
      tabUrl ||
      (cached && cached.searchUrl) ||
      `${urlObj.origin}/trade2/search/poe2/${encodeURIComponent(league)}/${encodeURIComponent(searchId)}`;

    const source = isLiveTabUrl(tabUrl) ? "live" : "passive";

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 4000);
    let payload;
    try {
      const response = await fetch(
        `${BACKEND_BASE_URL}/api/watchlists/${encodeURIComponent(searchId)}/live-hit`,
        {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            league,
            search_url: searchUrl,
            source,
            items: json.result,
          }),
          signal: controller.signal,
        }
      );

      if (!response.ok) {
        return;
      }

      payload = await response.json();
    } finally {
      clearTimeout(timeoutId);
    }

    const results = payload && Array.isArray(payload.results) ? payload.results : [];
    if (results.length > 0 && typeof details.tabId === "number" && details.tabId >= 0) {
      ext.tabs.sendMessage(details.tabId, { type: "SCORE_BADGES", results }).catch(() => {});
    }
  }

  async function handleCapturedBody(details, chunks) {
    const merged = mergeChunks(chunks);
    const text = decoder.decode(merged);
    if (!text) {
      return;
    }

    let json;
    try {
      json = JSON.parse(text);
    } catch (_) {
      return;
    }

    if (details.url.includes("/api/trade2/search/")) {
      await handleSearchResponse(details, json);
    } else if (details.url.includes("/api/trade2/fetch/")) {
      await handleFetchResponse(details, json);
    }
  }

  if (ext.webRequest && ext.webRequest.onBeforeRequest && typeof ext.webRequest.filterResponseData === "function") {
    ext.webRequest.onBeforeRequest.addListener(
      (details) => {
        if (bootstrapper && bootstrapper.activeBootstrapUrls.has(details.url)) {
          return;
        }

        let filter;
        try {
          filter = ext.webRequest.filterResponseData(details.requestId);
        } catch (_) {
          return;
        }

        const chunks = [];
        let copyFailed = false;

        filter.ondata = (event) => {
          // Zero-blocking pass-through: write downstream immediately before copying.
          filter.write(event.data);
          if (!copyFailed) {
            try {
              chunks.push(new Uint8Array(event.data.slice(0)));
            } catch (_) {
              copyFailed = true;
            }
          }
        };

        filter.onstop = () => {
          try {
            filter.close();
          } catch (_) {}
          if (!copyFailed && chunks.length > 0) {
            handleCapturedBody(details, chunks).catch(() => {});
          }
        };

        filter.onerror = () => {
          try {
            filter.disconnect();
          } catch (_) {}
        };
      },
      { urls: TRADE_API_URLS },
      ["blocking"]
    );
  }

  if (ext.tabs && ext.tabs.onRemoved) {
    ext.tabs.onRemoved.addListener((tabId) => {
      tabSearches.delete(tabId);
      saveCacheToSession().catch(() => {});
    });
  }

  async function resolveTabState(requestedTabId) {
    await loadCacheFromSession();

    let tab = null;
    if (typeof requestedTabId === "number" && requestedTabId >= 0) {
      tab = await safeGetTab(requestedTabId);
    } else if (ext.tabs && ext.tabs.query) {
      const tabs = await ext.tabs.query({ active: true, currentWindow: true }).catch(() => []);
      tab = tabs && tabs.length > 0 ? tabs[0] : null;
    }

    const tabId = tab ? tab.id : null;
    const tabUrl = (tab && tab.url) || "";
    let search = tabId !== null ? tabSearches.get(tabId) || null : null;

    if (!search && tabUrl) {
      const match = tabUrl.match(SEARCH_TAB_RE);
      if (match && match[2] && match[2] !== "live") {
        search = searchCache.get(match[2]) || null;
      }
    }

    return {
      tabId,
      tabUrl,
      search: search
        ? {
            searchId: search.searchId,
            league: search.league,
            origin: search.origin,
            searchUrl: search.searchUrl,
            resultCount: search.resultIds.length,
            total: search.total,
            updatedAt: search.updatedAt,
          }
        : null,
      bootstrap: bootstrapper ? bootstrapper.getStatus() : null,
    };
  }

  function broadcastProgress(progress) {
    try {
      const maybePromise = ext.runtime.sendMessage({
        type: "BOOTSTRAP_PROGRESS",
        progress,
      });
      if (maybePromise && typeof maybePromise.catch === "function") {
        maybePromise.catch(() => {});
      }
    } catch (_) {}
  }

  async function handleMessage(message) {
    if (!message || typeof message.type !== "string") {
      return { error: "Invalid message." };
    }

    if (message.type === "GET_TAB_STATE") {
      return resolveTabState(message.tabId);
    }

    if (message.type === "GET_BOOTSTRAP_STATUS") {
      return bootstrapper ? bootstrapper.getStatus() : { status: "idle" };
    }

    if (message.type === "CANCEL_BOOTSTRAP") {
      const cancelled = bootstrapper ? bootstrapper.cancel() : false;
      return { ok: cancelled, status: bootstrapper ? bootstrapper.getStatus() : null };
    }

    if (message.type === "START_BOOTSTRAP") {
      if (!bootstrapper) {
        return { started: false, error: "Bootstrapper unavailable." };
      }

      await loadCacheFromSession();
      const searchId = message.searchId;
      const meta =
        (searchId && searchCache.get(searchId)) ||
        (typeof message.tabId === "number" ? tabSearches.get(message.tabId) : null);

      if (!meta || !Array.isArray(meta.resultIds) || meta.resultIds.length === 0) {
        return {
          started: false,
          error: "No cached trade search results for this tab. Run or reload a search first.",
        };
      }

      const currentStatus = bootstrapper.getStatus();
      if (
        currentStatus.status === "running" ||
        currentStatus.status === "waiting" ||
        currentStatus.status === "uploading"
      ) {
        return {
          started: false,
          error: "A bootstrap is already running.",
          status: currentStatus,
        };
      }

      bootstrapper
        .startBootstrap({
          searchId: meta.searchId,
          label: message.label || `${meta.league || "PoE2"} - ${meta.searchId}`,
          league: meta.league,
          origin: meta.origin,
          searchUrl: meta.searchUrl,
          resultIds: meta.resultIds,
          maxItems: message.maxItems,
          onProgress: broadcastProgress,
        })
        .catch(() => {});

      return {
        started: true,
        status: bootstrapper.getStatus(),
      };
    }

    return { error: `Unknown message type: ${message.type}` };
  }

  if (ext.runtime && ext.runtime.onMessage) {
    ext.runtime.onMessage.addListener((message) => handleMessage(message));
  }

  loadCacheFromSession().catch(() => {});
})();
