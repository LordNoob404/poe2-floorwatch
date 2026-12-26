(function (root) {
  "use strict";

  const BACKEND_BASE_URL = "http://127.0.0.1:8787";
  const TRADE_API_URLS = [
    "https://*.pathofexile.com/api/trade2/search/*",
    "https://pathofexile.com/api/trade2/search/*",
    "https://*.pathofexile.com/api/trade2/fetch/*",
    "https://pathofexile.com/api/trade2/fetch/*",
    "https://*.pathofexile.com/api/trade/search/poe2/*",
    "https://pathofexile.com/api/trade/search/poe2/*",
    "https://*.pathofexile2.com/api/trade2/search/*",
    "https://pathofexile2.com/api/trade2/search/*",
    "https://*.pathofexile2.com/api/trade2/fetch/*",
    "https://pathofexile2.com/api/trade2/fetch/*",
    "https://*.pathofexile2.com/api/trade/search/*",
    "https://pathofexile2.com/api/trade/search/*",
    "https://*.pathofexile2.com/api/trade/fetch/*",
    "https://pathofexile2.com/api/trade/fetch/*",
  ];

  const ALL_HOST_ORIGINS = [
    "https://*.pathofexile.com/*",
    "https://pathofexile.com/*",
    "https://*.pathofexile2.com/*",
    "https://pathofexile2.com/*",
    `${BACKEND_BASE_URL}/*`,
  ];

  const MAX_CAPTURE_BYTES = 5 * 1024 * 1024;
  const ALLOWED_ORIGIN_RE = /^https:\/\/(?:[a-z0-9-]+\.)?pathofexile2?\.com$/i;
  const DEFAULT_MAX_ITEMS = 250;
  const HARD_MAX_ITEMS = 400;
  const CHUNK_SIZE = 10;
  const MIN_PARTIAL_UPLOAD = 20;

  const api = {
    BACKEND_BASE_URL,
    TRADE_API_URLS,
    ALL_HOST_ORIGINS,
    MAX_CAPTURE_BYTES,
    ALLOWED_ORIGIN_RE,
    DEFAULT_MAX_ITEMS,
    HARD_MAX_ITEMS,
    CHUNK_SIZE,
    MIN_PARTIAL_UPLOAD,
  };

  root.FloorWatchConstants = api;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
