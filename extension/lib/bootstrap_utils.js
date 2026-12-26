(function (root) {
  "use strict";

  function resolveConstants() {
    if (root.FloorWatchConstants) {
      return root.FloorWatchConstants;
    }
    if (typeof require === "function") {
      return require("./constants.js");
    }
    throw new Error("FloorWatchConstants module is not loaded.");
  }

  const { ALLOWED_ORIGIN_RE, DEFAULT_MAX_ITEMS, HARD_MAX_ITEMS } = resolveConstants();

  function normalizeOrigin(origin) {
    if (typeof origin === "string") {
      const trimmed = origin.trim().replace(/\/+$/, "");
      if (ALLOWED_ORIGIN_RE.test(trimmed)) {
        return trimmed;
      }
    }
    return "https://www.pathofexile.com";
  }

  function normalizeApiPrefix(apiPrefix) {
    if (typeof apiPrefix === "string") {
      const trimmed = apiPrefix.trim().replace(/\/+$/, "").toLowerCase();
      if (trimmed === "/api/trade" || trimmed === "/api/trade2") {
        return trimmed;
      }
    }
    return "/api/trade2";
  }

  function clampMaxItems(maxItems) {
    const num = Number(maxItems);
    if (!Number.isFinite(num) || num <= 0) {
      return DEFAULT_MAX_ITEMS;
    }
    return Math.max(1, Math.min(HARD_MAX_ITEMS, Math.floor(num)));
  }

  function chunkArray(items, size) {
    const chunks = [];
    for (let i = 0; i < items.length; i += size) {
      chunks.push(items.slice(i, i + size));
    }
    return chunks;
  }

  function mergeStratifiedEntries(slices, maxItems) {
    const cap = clampMaxItems(maxItems);
    const result = [];
    const seen = new Set();
    const validSlices = Array.isArray(slices)
      ? slices
          .map((s) => ({
            queryId: s && typeof s.queryId === "string" ? s.queryId : "",
            ids: Array.isArray(s && s.ids) ? s.ids.filter((id) => typeof id === "string" && id.length > 0) : [],
            share: s && typeof s.share === "number" && s.share > 0 ? s.share : 1,
          }))
          .filter((s) => s.ids.length > 0)
      : [];
    if (validSlices.length === 0) {
      return result;
    }

    const totalShare = validSlices.reduce((acc, s) => acc + s.share, 0);
    // Pass 1: allocate each slice's proportional share with global deduplication.
    for (const slice of validSlices) {
      const quota = Math.max(1, Math.floor((cap * slice.share) / totalShare));
      let added = 0;
      for (const id of slice.ids) {
        if (result.length >= cap || added >= quota) {
          break;
        }
        if (!seen.has(id)) {
          seen.add(id);
          result.push({ id, queryId: slice.queryId });
          added += 1;
        }
      }
    }

    // Pass 2: fill any remaining budget from leftover slice IDs in order.
    if (result.length < cap) {
      for (const slice of validSlices) {
        for (const id of slice.ids) {
          if (result.length >= cap) {
            break;
          }
          if (!seen.has(id)) {
            seen.add(id);
            result.push({ id, queryId: slice.queryId });
          }
        }
      }
    }
    return result;
  }

  function mergeStratifiedSlices(slices, maxItems) {
    return mergeStratifiedEntries(slices, maxItems).map((entry) => entry.id);
  }

  function groupEntriesByQuery(entries, size) {
    const groups = new Map();
    for (const entry of entries) {
      if (!entry || typeof entry.id !== "string" || entry.id.length === 0) {
        continue;
      }
      const qid = typeof entry.queryId === "string" ? entry.queryId : "";
      if (!groups.has(qid)) {
        groups.set(qid, []);
      }
      groups.get(qid).push(entry.id);
    }
    const chunks = [];
    for (const [queryId, ids] of groups.entries()) {
      for (const part of chunkArray(ids, size)) {
        chunks.push({ queryId, ids: part });
      }
    }
    return chunks;
  }

  async function interruptibleSleep(ms, isCancelled) {
    let remaining = Math.max(0, ms);
    while (remaining > 0) {
      if (isCancelled()) {
        return;
      }
      const step = Math.min(250, remaining);
      await new Promise((resolve) => setTimeout(resolve, step));
      remaining -= step;
    }
  }

  const api = {
    normalizeOrigin,
    normalizeApiPrefix,
    clampMaxItems,
    chunkArray,
    mergeStratifiedEntries,
    mergeStratifiedSlices,
    groupEntriesByQuery,
    interruptibleSleep,
  };

  root.FloorWatchBootstrapUtils = api;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
