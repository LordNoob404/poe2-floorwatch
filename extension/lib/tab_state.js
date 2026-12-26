(function (root) {
  "use strict";

  const ext = typeof browser !== "undefined" ? browser : typeof chrome !== "undefined" ? chrome : null;
  const { BACKEND_BASE_URL, ALL_HOST_ORIGINS } = root.FloorWatchConstants;
  const {
    SEARCH_TAB_RE,
    decodeLeague,
    isLiveTabUrl,
    normalizeSearchUrl,
  } = root.FloorWatchDomains;
  const bootstrapper = root.FloorWatchBootstrapper;

  const tabSearches = new Map();
  const searchCache = new Map();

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

  async function safeGetTab(tabId) {
    if (typeof tabId !== "number" || tabId < 0 || !ext || !ext.tabs) {
      return null;
    }
    try {
      return await ext.tabs.get(tabId);
    } catch (_) {
      return null;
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

  function synthesizeMeta({ searchId, urlSearchId, league, origin, apiPrefix, searchEndpointUrl, searchUrl, directLive }) {
    return {
      searchId,
      urlSearchId: urlSearchId || "",
      league: league || "",
      origin: origin || "https://www.pathofexile.com",
      apiPrefix: apiPrefix || "/api/trade2",
      searchEndpointUrl: searchEndpointUrl || "",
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

  async function checkHostPermissions(tabOrigin) {
    const checkOrigins = [
      tabOrigin ? `${tabOrigin}/*` : "https://www.pathofexile.com/*",
      `${BACKEND_BASE_URL}/*`,
    ];
    if (!ext || !ext.permissions || typeof ext.permissions.contains !== "function") {
      return { hasHostPermission: true, requiredOrigins: ALL_HOST_ORIGINS };
    }
    try {
      const granted = await ext.permissions.contains({ origins: checkOrigins });
      return { hasHostPermission: Boolean(granted), requiredOrigins: ALL_HOST_ORIGINS };
    } catch (_) {
      return { hasHostPermission: true, requiredOrigins: ALL_HOST_ORIGINS };
    }
  }

  async function resolveTabState(requestedTabId) {
    await loadCacheFromSession();

    let tab = null;
    if (typeof requestedTabId === "number" && requestedTabId >= 0) {
      tab = await safeGetTab(requestedTabId);
    } else if (ext && ext.tabs && ext.tabs.query) {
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
          const normTabUrl = normalizeSearchUrl(tabUrl);
          const tabMetaMatches = Boolean(
            search && (
              search.searchId === urlSearchId ||
              search.urlSearchId === urlSearchId ||
              (search.searchUrl && normalizeSearchUrl(search.searchUrl) === normTabUrl)
            )
          );
          if (tabMetaMatches && Array.isArray(search.resultIds) && search.resultIds.length > 0) {
            // Keep existing captured IDs (handles gzip ID differences between URL and API response).
          } else if (cachedById && (!tabMetaMatches || (search.resultIds.length === 0 && cachedById.resultIds.length > 0))) {
            search = cachedById;
          } else if (!tabMetaMatches) {
            search = synthesizeMeta({
              searchId: urlSearchId,
              urlSearchId,
              league,
              origin: tabOrigin,
              apiPrefix: "/api/trade2",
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
            apiPrefix: search.apiPrefix || "/api/trade2",
            searchEndpointUrl: search.searchEndpointUrl || "",
            searchUrl: search.searchUrl,
            resultCount: Array.isArray(search.resultIds) ? search.resultIds.length : 0,
            total: search.total || 0,
            directLive:
              isLiveUrl ||
              (Boolean(search.directLive) &&
                Array.isArray(search.resultIds) &&
                search.resultIds.length === 0 &&
                isLiveTabUrl(search.searchUrl)),
            inferredLabel: search.inferredLabel || "",
            unbootstrapped: Boolean(search.unbootstrapped),
            updatedAt: search.updatedAt,
          }
        : null,
      bootstrap: bootstrapper ? bootstrapper.getStatus() : null,
    };
  }

  const api = {
    tabSearches,
    searchCache,
    saveCacheToSession,
    loadCacheFromSession,
    safeGetTab,
    synthesizeMeta,
    inferLabelFromItems,
    updateUnbootstrappedBadge,
    checkHostPermissions,
    resolveTabState,
  };

  root.FloorWatchTabState = api;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
