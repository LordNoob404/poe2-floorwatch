(function (root) {
  "use strict";

  const {
    BACKEND_BASE_URL, DEFAULT_MAX_ITEMS, HARD_MAX_ITEMS, CHUNK_SIZE, MIN_PARTIAL_UPLOAD,
  } = root.FloorWatchConstants || require("./lib/constants.js");
  const {
    normalizeOrigin, normalizeApiPrefix, clampMaxItems, mergeStratifiedEntries,
    mergeStratifiedSlices, groupEntriesByQuery, interruptibleSleep,
  } = root.FloorWatchBootstrapUtils || require("./lib/bootstrap_utils.js");

  class RefCountedUrlSet {
    constructor() {
      this._counts = new Map();
    }

    add(url) {
      this._counts.set(url, (this._counts.get(url) || 0) + 1);
      return this;
    }

    delete(url) {
      const current = this._counts.get(url);
      if (!current) return false;
      if (current <= 1) this._counts.delete(url);
      else this._counts.set(url, current - 1);
      return true;
    }

    has(url) {
      return this._counts.has(url);
    }

    count(url) {
      return this._counts.get(url) || 0;
    }

    clear() {
      this._counts.clear();
    }

    get size() {
      return this._counts.size;
    }
  }

  const activeBootstrapUrls = new RefCountedUrlSet();
  let currentRun = null;
  let lastStatus = {
    status: "idle", fetched: 0, total: 0, waitMs: 0, reason: "idle",
    message: "", searchId: null, label: "", league: "", result: null, error: null,
  };

  function snapshotStatus(state) {
    const s = state || lastStatus;
    return {
      status: s.status, fetched: s.fetched, total: s.total, waitMs: s.waitMs,
      reason: s.reason, message: s.message, searchId: s.searchId, label: s.label,
      league: s.league, result: s.result, error: s.error,
    };
  }

  function getStatus() {
    return snapshotStatus(currentRun || lastStatus);
  }

  function cancel() {
    if (currentRun && (currentRun.status === "running" || currentRun.status === "waiting")) {
      currentRun.cancelled = true;
      currentRun.message = "Cancelling bootstrap...";
      currentRun.reason = "cancelling";
      lastStatus = snapshotStatus(currentRun);
      return true;
    }
    return false;
  }

  function emit(state, onProgress, patch) {
    Object.assign(state, patch);
    const snap = snapshotStatus(state);
    lastStatus = snap;
    if (typeof onProgress === "function") {
      try { onProgress(snap); } catch (_) {}
    }
    return snap;
  }

  function normalizeFetchEntries(resultIds, fetchEntries, searchId, cap) {
    const out = [];
    const seen = new Set();
    const source = Array.isArray(fetchEntries) && fetchEntries.length > 0
      ? fetchEntries
      : (Array.isArray(resultIds) ? resultIds.map((id) => ({ id, queryId: searchId })) : []);
    for (const entry of source) {
      const id = entry && typeof entry.id === "string" ? entry.id : "";
      if (!id || seen.has(id)) continue;
      seen.add(id);
      const qid = entry && typeof entry.queryId === "string" && entry.queryId.length > 0 ? entry.queryId : searchId;
      out.push({ id, queryId: qid });
      if (out.length >= cap) break;
    }
    return out;
  }

  async function postBootstrap(payload, doFetch) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 30000);
    try {
      const response = await doFetch(`${BACKEND_BASE_URL}/api/watchlists/bootstrap`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const text = await response.text();
          if (text) detail = `${detail}: ${text.slice(0, 200)}`;
        } catch (_) {}
        throw new Error(`Backend bootstrap upload failed (${detail})`);
      }
      return await response.json();
    } finally {
      clearTimeout(timeoutId);
    }
  }

  async function startBootstrap({
    searchId, label, league, origin, apiPrefix = "/api/trade2", searchUrl,
    resultIds, fetchEntries, allResultIdsOverride, resultTotal = null,
    maxItems = DEFAULT_MAX_ITEMS, instantBuyoutOnly = true,
    onProgress, fetchFn, pacer: customPacer,
  } = {}) {
    if (currentRun && (currentRun.status === "running" || currentRun.status === "waiting" || currentRun.status === "uploading")) {
      throw new Error("A bootstrap run is already in progress.");
    }
    if (!searchId || typeof searchId !== "string") throw new Error("Missing searchId for bootstrap.");
    const doFetch = fetchFn || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    if (!doFetch) throw new Error("No fetch implementation available.");

    const rl = root.FloorWatchRateLimit || require("./ratelimit.js");
    const pacer = customPacer || (typeof rl.getSharedPacer === "function"
      ? rl.getSharedPacer()
      : new rl.RateLimitPacer({
          sleep: (ms) => interruptibleSleep(ms, () => state.cancelled),
        }));
    if (typeof pacer.resetRunCounters === "function") pacer.resetRunCounters();
    else if (typeof pacer.reset === "function") pacer.reset();

    const safeOrigin = normalizeOrigin(origin);
    let activePrefix = normalizeApiPrefix(apiPrefix);
    let triedAlternatePrefix = false;
    const cap = clampMaxItems(maxItems);
    const allResultIds = Array.isArray(resultIds) ? resultIds.filter((id) => typeof id === "string" && id.length > 0) : [];
    const normalizedEntries = normalizeFetchEntries(allResultIds, fetchEntries, searchId, cap);
    const ids = normalizedEntries.map((entry) => entry.id);
    const trackingIds = Array.isArray(allResultIdsOverride)
      ? allResultIdsOverride.filter((id) => typeof id === "string" && id.length > 0)
      : allResultIds;
    const chunks = groupEntriesByQuery(normalizedEntries, CHUNK_SIZE);

    const state = {
      cancelled: false, status: "running", fetched: 0, total: ids.length, waitMs: 0,
      reason: "starting", message: `Starting bootstrap for ${ids.length} listing IDs...`,
      searchId, label: (label && String(label).trim()) || `${league || "PoE2"} - ${searchId}`,
      league: league || "", result: null, error: null,
    };
    currentRun = state;

    if (ids.length === 0) {
      currentRun = null;
      return emit(state, onProgress, {
        status: "error", reason: "empty",
        error: "No cached listing IDs available for this search.",
        message: "No cached listing IDs available for this search.",
      });
    }
    emit(state, onProgress, {});

    const collectedItems = [];
    const seenItemIds = new Set();
    let completedNormally = true;
    let aborted = false;

    try {
      for (let i = 0; i < chunks.length; i += 1) {
        if (state.cancelled) { completedNormally = false; break; }
        const chunk = chunks[i];
        const chunkQueryId = chunk.queryId || searchId;
        let url = `${safeOrigin}${activePrefix}/fetch/${chunk.ids.join(",")}?query=${encodeURIComponent(chunkQueryId)}`;

        const nowMs = typeof pacer.now === "function" ? pacer.now() : Date.now();
        const floorWait = pacer.lastRequestMs > 0
          ? Math.max(0, (pacer.minDelayMs ?? rl.MIN_DELAY_MS) - Math.max(0, nowMs - pacer.lastRequestMs))
          : 0;
        const scheduledWait = Math.max(0, pacer.nextAllowedMs - nowMs);
        const waitMs = Math.max(floorWait, scheduledWait);
        if (waitMs > 0) {
          emit(state, onProgress, {
            status: "waiting", waitMs, reason: pacer.lastReason,
            message: `Waiting ${(waitMs / 1000).toFixed(1)}s (${pacer.lastReason}) before batch ${i + 1}/${chunks.length}...`,
          });
        }
        await pacer.waitNext({ isCancelled: () => state.cancelled });
        if (state.cancelled) { completedNormally = false; break; }

        let retried429 = false;
        let chunkDone = false;
        while (!chunkDone) {
          if (state.cancelled) { completedNormally = false; break; }
          emit(state, onProgress, {
            status: "running", waitMs: 0, reason: "fetching",
            message: `Fetching batch ${i + 1}/${chunks.length} (${collectedItems.length}/${ids.length})...`,
          });

          let response, pace, json = null, retryWait = false;
          activeBootstrapUrls.add(url);
          try {
            response = await doFetch(url, { credentials: "include" });
            pace = pacer.recordResponse(response.status, response.headers);
            if (response.status === 429) {
              if (pace.abort || retried429) {
                aborted = true;
                completedNormally = false;
                const msg = pace.error || "Aborted after repeated HTTP 429 responses.";
                emit(state, onProgress, { status: "aborted", waitMs: pace.delayMs, reason: pace.reason, error: msg, message: msg });
                break;
              }
              retryWait = true;
            } else if (response.status === 404 && i === 0 && !triedAlternatePrefix) {
              triedAlternatePrefix = true;
              activePrefix = activePrefix === "/api/trade2" ? "/api/trade" : "/api/trade2";
              url = `${safeOrigin}${activePrefix}/fetch/${chunk.ids.join(",")}?query=${encodeURIComponent(chunkQueryId)}`;
              retryWait = true;
              pace = { delayMs: 0, reason: "api_prefix_fallback" };
            } else if (!response.ok) {
              aborted = true;
              completedNormally = false;
              const errMsg = `Trade fetch failed with HTTP ${response.status} on batch ${i + 1}/${chunks.length}.`;
              emit(state, onProgress, { status: "error", waitMs: 0, reason: "http_error", error: errMsg, message: errMsg });
              break;
            } else {
              json = await response.json();
            }
          } finally {
            activeBootstrapUrls.delete(url);
          }

          if (retryWait) {
            if (pace.reason === "api_prefix_fallback") {
              emit(state, onProgress, { status: "running", waitMs: 0, reason: pace.reason, message: `Retrying batch 1 with ${activePrefix}...` });
              continue;
            }
            retried429 = true;
            emit(state, onProgress, {
              status: "waiting", waitMs: pace.delayMs, reason: pace.reason,
              message: `HTTP 429 received. Backing off ${(pace.delayMs / 1000).toFixed(1)}s before retrying batch ${i + 1}/${chunks.length}...`,
            });
            await pacer.waitNext({ isCancelled: () => state.cancelled });
            continue;
          }

          const batchItems = Array.isArray(json && json.result) ? json.result : [];
          for (const item of batchItems) {
            if (item && typeof item === "object") {
              const iid = typeof item.id === "string" ? item.id : "";
              if (iid) { if (seenItemIds.has(iid)) continue; seenItemIds.add(iid); }
              collectedItems.push(item);
            }
          }
          emit(state, onProgress, {
            status: "running", fetched: collectedItems.length, waitMs: pace.delayMs,
            reason: pace.reason, message: `Fetched ${collectedItems.length}/${ids.length} items.`,
          });
          chunkDone = true;
        }
        if (aborted || state.cancelled) { completedNormally = false; break; }
      }

      const shouldUpload = collectedItems.length > 0 && (completedNormally || (state.cancelled && collectedItems.length >= MIN_PARTIAL_UPLOAD));
      if (shouldUpload) {
        emit(state, onProgress, {
          status: "uploading", fetched: collectedItems.length, waitMs: 0, reason: "upload",
          message: `Uploading ${collectedItems.length} items to FloorWatch backend...`,
        });
        const payload = {
          search_id: searchId,
          label: state.label,
          league: state.league,
          search_url: searchUrl || `${safeOrigin}/trade2/search/poe2/${encodeURIComponent(state.league)}/${encodeURIComponent(searchId)}`,
          instant_buyout_only: Boolean(instantBuyoutOnly),
          items: collectedItems,
          all_result_ids: trackingIds,
          result_total: typeof resultTotal === "number" && Number.isFinite(resultTotal) && resultTotal >= 0 ? Math.floor(resultTotal) : null,
        };
        const result = await postBootstrap(payload, doFetch);
        const finalStatus = state.cancelled ? "cancelled" : "completed";
        const mdapeText = result && typeof result.cv_mdape === "number" ? `, MdAPE ${(result.cv_mdape * 100).toFixed(1)}%` : "";
        return emit(state, onProgress, {
          status: finalStatus, fetched: collectedItems.length, waitMs: 0, reason: finalStatus, result, error: null,
          message: finalStatus === "cancelled"
            ? `Cancelled; uploaded ${result.ingested} items (${result.model_mode}${mdapeText}).`
            : `Done! Ingested ${result.ingested} (${result.quarantined} quarantined, ${result.model_mode}${mdapeText}).`,
        });
      }

      if (state.cancelled) {
        return emit(state, onProgress, {
          status: "cancelled", fetched: collectedItems.length, waitMs: 0, reason: "cancelled",
          message: `Cancelled after ${collectedItems.length} items (< ${MIN_PARTIAL_UPLOAD} minimum, not uploaded).`,
        });
      }
      return snapshotStatus(state);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      return emit(state, onProgress, { status: "error", waitMs: 0, reason: "exception", error: msg, message: msg });
    } finally {
      currentRun = null;
    }
  }

  const api = {
    BACKEND_BASE_URL, DEFAULT_MAX_ITEMS, HARD_MAX_ITEMS, CHUNK_SIZE, RefCountedUrlSet, activeBootstrapUrls,
    normalizeOrigin, normalizeApiPrefix, mergeStratifiedEntries, mergeStratifiedSlices,
    groupEntriesByQuery, startBootstrap, cancel, getStatus,
  };

  root.FloorWatchBootstrapper = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
