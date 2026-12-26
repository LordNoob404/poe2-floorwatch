(function (root) {
  "use strict";

  const SEARCH_API_RE = /^https:\/\/(?:[a-z0-9-]+\.)?pathofexile2?\.com(\/api\/trade2?)\/search\/(?:poe2\/)?([^/?#]+)/i;
  const FETCH_API_RE = /^https:\/\/(?:[a-z0-9-]+\.)?pathofexile2?\.com(\/api\/trade2?)\/fetch\//i;
  const SEARCH_TAB_RE = /^https:\/\/(?:[a-z0-9-]+\.)?pathofexile2?\.com\/trade2?\/search\/(?:poe2\/)?([^/?#]+)(?:\/([^/?#]+))?/i;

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

  function extractTabSearchId(tabUrl) {
    if (typeof tabUrl !== "string" || !tabUrl) {
      return "";
    }
    const m = tabUrl.match(SEARCH_TAB_RE);
    return m && m[2] && m[2] !== "live" ? m[2] : "";
  }

  function normalizeSearchUrl(url) {
    if (typeof url !== "string" || !url) {
      return "";
    }
    try {
      const parsed = new URL(url);
      let path = parsed.pathname.replace(/\/+$/, "");
      if (path.endsWith("/live")) {
        path = path.slice(0, -5).replace(/\/+$/, "");
      }
      return `${parsed.origin}${path}`.toLowerCase();
    } catch (_) {
      return url.replace(/[?#].*$/, "").replace(/\/live\/?$/, "").replace(/\/+$/, "").toLowerCase();
    }
  }

  function fallbackSearchUrl(origin, league, searchId) {
    const seg = String(origin || "").toLowerCase().includes("pathofexile2") ? "trade" : "trade2";
    return `${origin}/${seg}/search/poe2/${encodeURIComponent(league)}/${encodeURIComponent(searchId)}`;
  }

  function extractSearchEndpointUrl(detailsUrl, searchId) {
    try {
      const parsed = new URL(detailsUrl);
      let path = parsed.pathname.replace(/\/+$/, "");
      if (searchId && path.endsWith(`/${searchId}`)) {
        path = path.slice(0, -(searchId.length + 1));
      }
      return `${parsed.origin}${path}`;
    } catch (_) {
      return "";
    }
  }

  async function decodeGzipSearchId(searchId) {
    if (
      typeof searchId !== "string" ||
      !searchId.startsWith("H4sI") ||
      typeof DecompressionStream !== "function"
    ) {
      return null;
    }
    try {
      let b64 = searchId.replace(/-/g, "+").replace(/_/g, "/");
      const pad = b64.length % 4;
      if (pad) {
        b64 += "=".repeat(4 - pad);
      }
      const raw = atob(b64);
      const bytes = new Uint8Array(raw.length);
      for (let i = 0; i < raw.length; i += 1) {
        bytes[i] = raw.charCodeAt(i);
      }
      const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
      const text = await new Response(stream).text();
      const parsed = JSON.parse(text);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_) {
      return null;
    }
  }

  function buildPostSearchCandidates(meta, preferredCand) {
    const origin = (meta && meta.origin) || "https://www.pathofexile.com";
    const isPoE2Domain = origin.toLowerCase().includes("pathofexile2");
    const encodedLeague = encodeURIComponent((meta && meta.league) || "");
    const raw = [];
    if (preferredCand && preferredCand.url) {
      raw.push(preferredCand);
    }
    if (meta && meta.searchEndpointUrl) {
      try {
        const ep = new URL(meta.searchEndpointUrl);
        if (ep.protocol === "https:" && /(?:^|\.)pathofexile2?\.com$/i.test(ep.hostname)) {
          const epPrefix = ep.pathname.toLowerCase().startsWith("/api/trade2") ? "/api/trade2" : "/api/trade";
          raw.push({ origin: ep.origin, apiPrefix: epPrefix, url: `${ep.origin}${ep.pathname}` });
        }
      } catch (_) {}
    }
    if (meta && meta.apiPrefix) {
      raw.push({ origin, apiPrefix: meta.apiPrefix, url: `${origin}${meta.apiPrefix}/search/poe2/${encodedLeague}` });
    }
    raw.push({ origin, apiPrefix: "/api/trade2", url: `${origin}/api/trade2/search/poe2/${encodedLeague}` });
    if (isPoE2Domain) {
      raw.push({ origin, apiPrefix: "/api/trade", url: `${origin}/api/trade/search/poe2/${encodedLeague}` });
      raw.push({ origin: "https://www.pathofexile2.com", apiPrefix: "/api/trade2", url: `https://www.pathofexile2.com/api/trade2/search/poe2/${encodedLeague}` });
      raw.push({ origin: "https://www.pathofexile2.com", apiPrefix: "/api/trade", url: `https://www.pathofexile2.com/api/trade/search/poe2/${encodedLeague}` });
      raw.push({ origin: "https://www.pathofexile.com", apiPrefix: "/api/trade2", url: `https://www.pathofexile.com/api/trade2/search/poe2/${encodedLeague}` });
    } else {
      raw.push({ origin: "https://www.pathofexile.com", apiPrefix: "/api/trade2", url: `https://www.pathofexile.com/api/trade2/search/poe2/${encodedLeague}` });
    }
    raw.push({ origin, apiPrefix: "/api/trade2", url: `${origin}/api/trade2/search/${encodedLeague}` });

    const out = [];
    const seen = new Set();
    for (const cand of raw) {
      const key = cand.url.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        out.push(cand);
      }
    }
    return out;
  }

  const api = {
    SEARCH_API_RE,
    FETCH_API_RE,
    SEARCH_TAB_RE,
    decodeLeague,
    isLiveTabUrl,
    extractTabSearchId,
    normalizeSearchUrl,
    fallbackSearchUrl,
    extractSearchEndpointUrl,
    decodeGzipSearchId,
    buildPostSearchCandidates,
  };

  root.FloorWatchDomains = api;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
