(function (root) {
  "use strict";

  const BACKEND_BASE_URL = "http://127.0.0.1:8787";
  const DEFAULT_MAX_ITEMS = 250;
  const HARD_MAX_ITEMS = 400;
  const CHUNK_SIZE = 10;
  const MIN_PARTIAL_UPLOAD = 20;
  const ALLOWED_ORIGINS = new Set([
    "https://www.pathofexile.com",
    "https://www.pathofexile2.com",
  ]);

  const activeBootstrapUrls = new Set();

  let currentRun = null;
  let lastStatus = {
    status: "idle",
    fetched: 0,
    total: 0,
    waitMs: 0,
    reason: "idle",
    message: "",
    searchId: null,
    label: "",
    league: "",
    result: null,
    error: null,
  };

  function resolveRateLimitModule() {
    if (root.FloorWatchRateLimit) {
      return root.FloorWatchRateLimit;
    }
    if (typeof require === "function") {
      return require("./ratelimit.js");
    }
    throw new Error("FloorWatchRateLimit module is not loaded.");
  }

  function snapshotStatus(state) {
    const src = state || lastStatus;
    return {
      status: src.status,
      fetched: src.fetched,
      total: src.total,
      waitMs: src.waitMs,
      reason: src.reason,
      message: src.message,
      searchId: src.searchId,
      label: src.label,
      league: src.league,
      result: src.result,
      error: src.error,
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

  function normalizeOrigin(origin) {
    if (typeof origin === "string") {
      const trimmed = origin.replace(/\/+$/, "");
      if (ALLOWED_ORIGINS.has(trimmed)) {
        return trimmed;
      }
    }
    return "https://www.pathofexile.com";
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

  function emit(state, onProgress, patch) {
    Object.assign(state, patch);
    const snap = snapshotStatus(state);
    lastStatus = snap;
    if (typeof onProgress === "function") {
      try {
        onProgress(snap);
      } catch (_) {
        // Never allow UI progress listener errors to break bootstrap.
      }
    }
    return snap;
  }

  async function postBootstrap(payload, doFetch) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 30000);
    try {
      const response = await doFetch(`${BACKEND_BASE_URL}/api/watchlists/bootstrap`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });

      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const text = await response.text();
          if (text) {
            detail = `${detail}: ${text.slice(0, 200)}`;
          }
        } catch (_) {}
        throw new Error(`Backend bootstrap upload failed (${detail})`);
      }

      return await response.json();
    } finally {
      clearTimeout(timeoutId);
    }
  }

  async function startBootstrap({
    searchId,
    label,
    league,
    origin,
    searchUrl,
    resultIds,
    maxItems = DEFAULT_MAX_ITEMS,
    instantBuyoutOnly = true,
    onProgress,
    fetchFn,
    pacer: customPacer,
  } = {}) {
    if (currentRun && (currentRun.status === "running" || currentRun.status === "waiting" || currentRun.status === "uploading")) {
      throw new Error("A bootstrap run is already in progress.");
    }

    if (!searchId || typeof searchId !== "string") {
      throw new Error("Missing searchId for bootstrap.");
    }

    const doFetch = fetchFn || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    if (!doFetch) {
      throw new Error("No fetch implementation available.");
    }

    const rl = resolveRateLimitModule();
    const pacer = customPacer || new rl.RateLimitPacer({
      sleep: (ms) => interruptibleSleep(ms, () => state.cancelled),
    });
    pacer.reset();

    const safeOrigin = normalizeOrigin(origin);
    const cap = clampMaxItems(maxItems);
    const allResultIds = Array.isArray(resultIds)
      ? resultIds.filter((id) => typeof id === "string" && id.length > 0)
      : [];
    const ids = allResultIds.slice(0, cap);
    const chunks = chunkArray(ids, CHUNK_SIZE);

    const state = {
      cancelled: false,
      status: "running",
      fetched: 0,
      total: ids.length,
      waitMs: 0,
      reason: "starting",
      message: `Starting bootstrap for ${ids.length} listing IDs...`,
      searchId,
      label: (label && String(label).trim()) || `${league || "PoE2"} - ${searchId}`,
      league: league || "",
      result: null,
      error: null,
    };
    currentRun = state;

    if (ids.length === 0) {
      currentRun = null;
      return emit(state, onProgress, {
        status: "error",
        reason: "empty",
        error: "No cached listing IDs available for this search.",
        message: "No cached listing IDs available for this search.",
      });
    }

    emit(state, onProgress, {});

    const collectedItems = [];
    let completedNormally = true;
    let aborted = false;

    try {
      for (let i = 0; i < chunks.length; i += 1) {
        if (state.cancelled) {
          completedNormally = false;
          break;
        }

        const chunk = chunks[i];
        const url = `${safeOrigin}/api/trade2/fetch/${chunk.join(",")}?query=${encodeURIComponent(searchId)}`;

        if (i > 0) {
          const nowMs = pacer.now();
          const scheduledWait = Math.max(0, pacer.nextAllowedMs - nowMs);
          if (scheduledWait > 0) {
            emit(state, onProgress, {
              status: "waiting",
              waitMs: scheduledWait,
              reason: pacer.lastReason,
              message: `Waiting ${(scheduledWait / 1000).toFixed(1)}s (${pacer.lastReason}) before batch ${i + 1}/${chunks.length}...`,
            });
          }
          await pacer.waitNext();
        } else {
          pacer.lastRequestMs = pacer.now();
        }

        if (state.cancelled) {
          completedNormally = false;
          break;
        }

        let retried429 = false;
        let chunkDone = false;

        while (!chunkDone) {
          if (state.cancelled) {
            completedNormally = false;
            break;
          }

          emit(state, onProgress, {
            status: "running",
            waitMs: 0,
            reason: "fetching",
            message: `Fetching batch ${i + 1}/${chunks.length} (${collectedItems.length}/${ids.length})...`,
          });

          let response;
          let pace;
          let json = null;
          let retryWait = false;
          activeBootstrapUrls.add(url);
          try {
            response = await doFetch(url, { credentials: "include" });
            pace = pacer.recordResponse(response.status, response.headers);

            if (response.status === 429) {
              if (pace.abort || retried429) {
                aborted = true;
                completedNormally = false;
                emit(state, onProgress, {
                  status: "aborted",
                  waitMs: pace.delayMs,
                  reason: pace.reason,
                  error: pace.error || "Aborted after repeated HTTP 429 responses.",
                  message: pace.error || "Aborted after repeated HTTP 429 responses.",
                });
                break;
              }
              retryWait = true;
            } else if (!response.ok) {
              aborted = true;
              completedNormally = false;
              const errMsg = `Trade fetch failed with HTTP ${response.status} on batch ${i + 1}/${chunks.length}.`;
              emit(state, onProgress, {
                status: "error",
                waitMs: 0,
                reason: "http_error",
                error: errMsg,
                message: errMsg,
              });
              break;
            } else {
              json = await response.json();
            }
          } finally {
            activeBootstrapUrls.delete(url);
          }

          if (retryWait) {
            retried429 = true;
            emit(state, onProgress, {
              status: "waiting",
              waitMs: pace.delayMs,
              reason: pace.reason,
              message: `HTTP 429 received. Backing off ${(pace.delayMs / 1000).toFixed(1)}s before retrying batch ${i + 1}/${chunks.length}...`,
            });
            await pacer.waitNext();
            continue;
          }

          const batchItems = Array.isArray(json && json.result) ? json.result : [];
          for (const item of batchItems) {
            if (item && typeof item === "object") {
              collectedItems.push(item);
            }
          }

          emit(state, onProgress, {
            status: "running",
            fetched: collectedItems.length,
            waitMs: pace.delayMs,
            reason: pace.reason,
            message: `Fetched ${collectedItems.length}/${ids.length} items.`,
          });
          chunkDone = true;
        }

        if (aborted || state.cancelled) {
          completedNormally = false;
          break;
        }
      }

      const shouldUpload =
        collectedItems.length > 0 &&
        (completedNormally || (state.cancelled && collectedItems.length >= MIN_PARTIAL_UPLOAD));

      if (shouldUpload) {
        emit(state, onProgress, {
          status: "uploading",
          fetched: collectedItems.length,
          waitMs: 0,
          reason: "upload",
          message: `Uploading ${collectedItems.length} items to FloorWatch backend...`,
        });

        const payload = {
          search_id: searchId,
          label: state.label,
          league: state.league,
          search_url: searchUrl || `${safeOrigin}/trade2/search/poe2/${encodeURIComponent(state.league)}/${encodeURIComponent(searchId)}`,
          instant_buyout_only: Boolean(instantBuyoutOnly),
          items: collectedItems,
          all_result_ids: allResultIds,
        };

        const result = await postBootstrap(payload, doFetch);
        const finalStatus = state.cancelled ? "cancelled" : "completed";
        const mdapeText =
          result && typeof result.cv_mdape === "number"
            ? `, MdAPE ${(result.cv_mdape * 100).toFixed(1)}%`
            : "";
        return emit(state, onProgress, {
          status: finalStatus,
          fetched: collectedItems.length,
          waitMs: 0,
          reason: finalStatus,
          result,
          error: null,
          message:
            finalStatus === "cancelled"
              ? `Cancelled; uploaded ${result.ingested} items (${result.model_mode}${mdapeText}).`
              : `Done! Ingested ${result.ingested} (${result.quarantined} quarantined, ${result.model_mode}${mdapeText}).`,
        });
      }

      if (state.cancelled) {
        return emit(state, onProgress, {
          status: "cancelled",
          fetched: collectedItems.length,
          waitMs: 0,
          reason: "cancelled",
          message: `Cancelled after ${collectedItems.length} items (< ${MIN_PARTIAL_UPLOAD} minimum, not uploaded).`,
        });
      }

      return snapshotStatus(state);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      return emit(state, onProgress, {
        status: "error",
        waitMs: 0,
        reason: "exception",
        error: msg,
        message: msg,
      });
    } finally {
      currentRun = null;
    }
  }

  const api = {
    BACKEND_BASE_URL,
    DEFAULT_MAX_ITEMS,
    HARD_MAX_ITEMS,
    CHUNK_SIZE,
    activeBootstrapUrls,
    startBootstrap,
    cancel,
    getStatus,
  };

  root.FloorWatchBootstrapper = api;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
