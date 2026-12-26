(function () {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : chrome;
  const BACKEND_BASE_URL = "http://127.0.0.1:8787";
  const TRADE_API_URLS = [
    "https://*.pathofexile.com/api/trade2/search/*",
    "https://pathofexile.com/api/trade2/search/*",
    "https://*.pathofexile.com/api/trade2/fetch/*",
    "https://pathofexile.com/api/trade2/fetch/*",
    "https://*.pathofexile2.com/api/trade2/search/*",
    "https://pathofexile2.com/api/trade2/search/*",
    "https://*.pathofexile2.com/api/trade2/fetch/*",
    "https://pathofexile2.com/api/trade2/fetch/*",
  ];

  const SEARCH_API_RE = /^https:\/\/(?:[a-z0-9-]+\.)?pathofexile2?\.com\/api\/trade2\/search\/(?:poe2\/)?([^/?#]+)/i;
  const SEARCH_TAB_RE = /^https:\/\/(?:[a-z0-9-]+\.)?pathofexile2?\.com\/trade2?\/search\/(?:poe2\/)?([^/?#]+)(?:\/([^/?#]+))?/i;
  const MAX_CAPTURE_BYTES = 5 * 1024 * 1024;

  const bootstrapper = globalThis.FloorWatchBootstrapper;
  const tabSearches = new Map();
  const searchCache = new Map();
  const decoder = new TextDecoder("utf-8");

  function getCacheStorage() {
    if (ext && ext.storage && ext.storage.session) {
      return ext.storage.session;
    }
    if (ext && ext.storage && ext.storage.local) {
      return ext.storage.local;
    }
    return null;
  }

  async function saveCacheToSession() {
    const store = getCacheStorage();
    if (!store) {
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
      await store.set({
        floorwatch_tab_searches: tabsObj,
        floorwatch_search_cache: searchesObj,
      });
    } catch (_) {
      // Session/local cache storage is best-effort.
    }
  }

  async function loadCacheFromSession() {
    const store = getCacheStorage();
    if (!store) {
      return;
    }
    try {
      const data = await store.get([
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

  function inferLabelFromItems(items, league) {
    if (!Array.isArray(items) || items.length === 0) {
      return "";
    }
    const first = items[0];
    const item = first && typeof first === "object" && first.item ? first.item : first;
    if (!item || typeof item !== "object") {
      return "";
    }
    const rawName = typeof item.name === "string" ? item.name.trim() : "";
    const rawBase = typeof item.baseType === "string" ? item.baseType.trim() : "";
    const baseName = rawName || rawBase;
    if (!baseName) {
      return "";
    }
    return league ? `${baseName} (${league})` : baseName;
  }

  function synthesizeMeta({ searchId, league, origin, searchUrl, directLive }) {
    return {
      searchId,
      league: league || "",
      origin: origin || "https://www.pathofexile.com",
      searchUrl: searchUrl || "",
      resultIds: [],
      total: 0,
      directLive: Boolean(directLive),
      inferredLabel: "",
      unbootstrapped: false,
      updatedAt: new Date().toISOString(),
    };
  }

  function updateUnbootstrappedBadge(tabId, isUnbootstrapped) {
    if (typeof tabId !== "number" || tabId < 0) {
      return;
    }
    const actionApi = ext && ext.action;
    if (!actionApi || typeof actionApi.setBadgeText !== "function") {
      return;
    }
    try {
      if (isUnbootstrapped) {
        const p1 = actionApi.setBadgeText({ tabId, text: "!" });
        if (p1 && typeof p1.catch === "function") {
          p1.catch(() => {});
        }
        if (typeof actionApi.setBadgeBackgroundColor === "function") {
          const p2 = actionApi.setBadgeBackgroundColor({ tabId, color: "#f59e0b" });
          if (p2 && typeof p2.catch === "function") {
            p2.catch(() => {});
          }
        }
      } else {
        const p = actionApi.setBadgeText({ tabId, text: "" });
        if (p && typeof p.catch === "function") {
          p.catch(() => {});
        }
      }
    } catch (_) {}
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
    const prev = searchCache.get(json.id);

    const meta = {
      searchId: json.id,
      league,
      origin: urlObj.origin,
      searchUrl,
      resultIds: json.result.filter((id) => typeof id === "string" && id.length > 0),
      total: typeof json.total === "number" ? json.total : json.result.length,
      directLive: false,
      inferredLabel: (prev && prev.inferredLabel) || "",
      unbootstrapped: Boolean(prev && prev.unbootstrapped),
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
    const hasRealCachedById = (() => {
      const existing = searchCache.get(searchId);
      return Boolean(existing && Array.isArray(existing.resultIds) && existing.resultIds.length > 0);
    })();
    let meta = searchCache.get(searchId) || null;
    if (!meta && typeof details.tabId === "number" && details.tabId >= 0) {
      const tabMeta = tabSearches.get(details.tabId);
      if (tabMeta && tabMeta.searchId === searchId) {
        meta = tabMeta;
      }
    }

    let league = (meta && meta.league) || "";
    if (!league && tabUrl) {
      const tabMatch = tabUrl.match(SEARCH_TAB_RE);
      if (tabMatch) {
        league = decodeLeague(tabMatch[1]);
      }
    }

    const searchUrl =
      tabUrl ||
      (meta && meta.searchUrl) ||
      `${urlObj.origin}/trade2/search/poe2/${encodeURIComponent(league)}/${encodeURIComponent(searchId)}`;

    let cacheDirty = false;
    if (!hasRealCachedById && !meta && tabUrl && SEARCH_TAB_RE.test(tabUrl)) {
      meta = synthesizeMeta({
        searchId,
        league,
        origin: urlObj.origin,
        searchUrl,
        directLive: isLiveTabUrl(tabUrl),
      });
      searchCache.set(searchId, meta);
      if (typeof details.tabId === "number" && details.tabId >= 0) {
        tabSearches.set(details.tabId, meta);
      }
      cacheDirty = true;
    } else if (!meta) {
      meta = synthesizeMeta({
        searchId,
        league,
        origin: urlObj.origin,
        searchUrl,
        directLive: isLiveTabUrl(tabUrl),
      });
      searchCache.set(searchId, meta);
      if (typeof details.tabId === "number" && details.tabId >= 0) {
        tabSearches.set(details.tabId, meta);
      }
      cacheDirty = true;
    }

    const inferredLabel = inferLabelFromItems(json.result, league);
    if (inferredLabel && !meta.inferredLabel) {
      meta.inferredLabel = inferredLabel;
      meta.updatedAt = new Date().toISOString();
      searchCache.set(searchId, meta);
      if (typeof details.tabId === "number" && details.tabId >= 0) {
        tabSearches.set(details.tabId, meta);
      }
      cacheDirty = true;
    }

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

      if (response.status === 404) {
        meta.unbootstrapped = true;
        meta.updatedAt = new Date().toISOString();
        searchCache.set(searchId, meta);
        if (typeof details.tabId === "number" && details.tabId >= 0) {
          tabSearches.set(details.tabId, meta);
        }
        cacheDirty = true;
        updateUnbootstrappedBadge(details.tabId, true);
        if (cacheDirty) {
          await saveCacheToSession();
        }
        return;
      }

      if (!response.ok) {
        if (cacheDirty) {
          await saveCacheToSession();
        }
        return;
      }

      if (response.status === 200) {
        if (meta.unbootstrapped) {
          meta.unbootstrapped = false;
          meta.updatedAt = new Date().toISOString();
          searchCache.set(searchId, meta);
          if (typeof details.tabId === "number" && details.tabId >= 0) {
            tabSearches.set(details.tabId, meta);
          }
          cacheDirty = true;
        }
        updateUnbootstrappedBadge(details.tabId, false);
      }

      payload = await response.json();
    } finally {
      clearTimeout(timeoutId);
    }

    if (cacheDirty) {
      await saveCacheToSession();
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

  async function checkHostPermissions(tabOrigin) {
    const origins = [
      tabOrigin ? `${tabOrigin}/*` : "https://www.pathofexile.com/*",
      `${BACKEND_BASE_URL}/*`,
    ];
    if (!ext || !ext.permissions || typeof ext.permissions.contains !== "function") {
      return { hasHostPermission: true, requiredOrigins: origins };
    }
    try {
      const granted = await ext.permissions.contains({ origins });
      return { hasHostPermission: Boolean(granted), requiredOrigins: origins };
    } catch (_) {
      return { hasHostPermission: true, requiredOrigins: origins };
    }
  }

  async function tryFetchSearchIds(meta) {
    if (!meta || !meta.searchId || !meta.league) {
      return null;
    }
    const origin = meta.origin || "https://www.pathofexile.com";
    const encodedLeague = encodeURIComponent(meta.league);
    const encodedId = encodeURIComponent(meta.searchId);
    const candidates = [
      `${origin}/api/trade2/search/poe2/${encodedLeague}/${encodedId}`,
      `${origin}/api/trade2/search/${encodedLeague}/${encodedId}`,
    ];
    for (const url of candidates) {
      if (bootstrapper && bootstrapper.activeBootstrapUrls) {
        bootstrapper.activeBootstrapUrls.add(url);
      }
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 6000);
      try {
        const resp = await fetch(url, {
          credentials: "include",
          signal: controller.signal,
        });
        if (resp.status === 404) {
          continue;
        }
        if (!resp.ok) {
          return null;
        }
        const json = await resp.json();
        if (json && Array.isArray(json.result) && json.result.length > 0) {
          return {
            resultIds: json.result.filter((id) => typeof id === "string" && id.length > 0),
            total: typeof json.total === "number" ? json.total : json.result.length,
          };
        }
      } catch (_) {
        return null;
      } finally {
        clearTimeout(timer);
        if (bootstrapper && bootstrapper.activeBootstrapUrls) {
          bootstrapper.activeBootstrapUrls.delete(url);
        }
      }
    }
    return null;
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
    const isLiveUrl = isLiveTabUrl(tabUrl);
    let tabOrigin = "https://www.pathofexile.com";
    let search = tabId !== null ? tabSearches.get(tabId) || null : null;

    if (tabUrl) {
      const match = tabUrl.match(SEARCH_TAB_RE);
      if (match) {
        const league = decodeLeague(match[1]);
        const urlSearchId = match[2] && match[2] !== "live" ? match[2] : "";
        try {
          tabOrigin = new URL(tabUrl).origin;
        } catch (_) {}

        if (urlSearchId) {
          const cachedById = searchCache.get(urlSearchId) || null;
          if (cachedById && (!search || search.searchId !== urlSearchId || (search.resultIds.length === 0 && cachedById.resultIds.length > 0))) {
            search = cachedById;
          } else if (!search || search.searchId !== urlSearchId) {
            search = synthesizeMeta({
              searchId: urlSearchId,
              league,
              origin: tabOrigin,
              searchUrl: tabUrl,
              directLive: isLiveUrl,
            });
          } else if (search.resultIds.length === 0 && !isLiveUrl && search.directLive) {
            search.directLive = false;
          }
        }
      }
    }

    const permInfo = await checkHostPermissions(tabOrigin);

    return {
      tabId,
      tabUrl,
      isLiveUrl,
      hasHostPermission: permInfo.hasHostPermission,
      requiredOrigins: permInfo.requiredOrigins,
      search: search
        ? {
            searchId: search.searchId,
            league: search.league,
            origin: search.origin,
            searchUrl: search.searchUrl,
            resultCount: Array.isArray(search.resultIds) ? search.resultIds.length : 0,
            total: search.total || 0,
            directLive: isLiveUrl || (Boolean(search.directLive) && Array.isArray(search.resultIds) && search.resultIds.length === 0 && isLiveTabUrl(search.searchUrl)),
            inferredLabel: search.inferredLabel || "",
            unbootstrapped: Boolean(search.unbootstrapped),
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

    if (message.type === "RELOAD_TAB") {
      const tabId = typeof message.tabId === "number" ? message.tabId : null;
      if (tabId !== null && ext.tabs && typeof ext.tabs.reload === "function") {
        await ext.tabs.reload(tabId);
        return { ok: true };
      }
      return { ok: false, error: "Unable to reload tab." };
    }

    if (message.type === "START_BOOTSTRAP") {
      if (!bootstrapper) {
        return { started: false, error: "Bootstrapper unavailable." };
      }

      await loadCacheFromSession();
      const searchId = message.searchId;
      let meta =
        (searchId && searchCache.get(searchId)) ||
        (typeof message.tabId === "number" ? tabSearches.get(message.tabId) : null);

      if ((!meta || !Array.isArray(meta.resultIds) || meta.resultIds.length === 0) && searchId) {
        const tabState = await resolveTabState(message.tabId);
        const seedMeta = meta || (tabState.search ? synthesizeMeta({
          searchId: tabState.search.searchId,
          league: tabState.search.league,
          origin: tabState.search.origin,
          searchUrl: tabState.search.searchUrl,
          directLive: tabState.search.directLive,
        }) : null);
        if (seedMeta) {
          const fetched = await tryFetchSearchIds(seedMeta);
          if (fetched && fetched.resultIds.length > 0) {
            seedMeta.resultIds = fetched.resultIds;
            seedMeta.total = fetched.total;
            seedMeta.directLive = false;
            seedMeta.updatedAt = new Date().toISOString();
            searchCache.set(seedMeta.searchId, seedMeta);
            if (typeof message.tabId === "number" && message.tabId >= 0) {
              tabSearches.set(message.tabId, seedMeta);
            }
            await saveCacheToSession();
            meta = seedMeta;
          }
        }
      }

      if (!meta || !Array.isArray(meta.resultIds) || meta.resultIds.length === 0) {
        return {
          started: false,
          error: "No cached listing IDs yet. Click 'Reload Search Tab' (or press Search on the page) to capture IDs.",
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
