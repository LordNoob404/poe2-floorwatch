(function () {
  "use strict";
  const root = typeof globalThis !== "undefined" ? globalThis : self;

  const STORAGE_KEY = "floorwatch_gather_queue";
  const DEFAULT_ITEM_CAP = 150;
  const MAX_ITEM_CAP = 400;
  const DEFAULT_RUN_CAP = 500;
  const DEFAULT_RECENT_TTL_MS = 15 * 60 * 1000;
  const CHUNK_SIZE = 10;
  const SEARCH_TIMEOUT_MS = 10000;
  const BACKEND_TIMEOUT_MS = 20000;

  const getMod = (g, p) => root[g] || (typeof require === "function" ? require(p) : null);
  const cloneObj = (v) => (v && typeof v === "object" ? JSON.parse(JSON.stringify(v)) : null);
  const roundPrice = (n) => Math.max(1, Math.round(n * 10) / 10);
  const clampCap = (v, max, fb) => { const n = Number(v); return Number.isFinite(n) && n > 0 ? Math.max(1, Math.min(max, Math.floor(n))) : fb; };

  function hasActivePenalty(headers) {
    const rl = getMod("FloorWatchRateLimit", "../ratelimit.js");
    if (!rl?.parseRateLimitHeaders || !headers) return false;
    try {
      const p = rl.parseRateLimitHeaders(headers);
      return [...(p.ipState || []), ...(p.accountState || [])].some((s) => s.activePenaltySec > 0);
    } catch (_) { return false; }
  }

  function withFilters(baseQuery, { minPrice, maxPrice, corrupted } = {}) {
    const q = cloneObj(baseQuery) || {};
    q.filters = q.filters && typeof q.filters === "object" ? q.filters : {};
    if (typeof minPrice === "number" || typeof maxPrice === "number") {
      const t = (q.filters.trade_filters = q.filters.trade_filters && typeof q.filters.trade_filters === "object" ? q.filters.trade_filters : {});
      const tf = (t.filters = t.filters && typeof t.filters === "object" ? t.filters : {});
      const next = { ...(tf.price && typeof tf.price === "object" ? tf.price : {}), option: (tf.price && tf.price.option) || "exalted" };
      if (typeof minPrice === "number") next.min = minPrice;
      if (typeof maxPrice === "number") next.max = maxPrice;
      tf.price = next;
    }
    if (corrupted === "true" || corrupted === "false") {
      const m = (q.filters.misc_filters = q.filters.misc_filters && typeof q.filters.misc_filters === "object" ? q.filters.misc_filters : {});
      const mf = (m.filters = m.filters && typeof m.filters === "object" ? m.filters : {});
      mf.corrupted = { option: corrupted };
    }
    return q;
  }

  function buildMultiBandSlices(baseQuery, priorExalt) {
    if (!baseQuery || typeof baseQuery !== "object") return [{ name: "default", query: null, sort: { price: "asc" } }];
    const hasCorr = Boolean(baseQuery.filters?.misc_filters?.filters?.corrupted);
    const prior = Number(priorExalt), hasPrior = Number.isFinite(prior) && prior > 0;
    const slices = hasPrior
      ? [{ name: "price_low", query: withFilters(baseQuery, { maxPrice: roundPrice(prior * 0.9) }), sort: { price: "asc" } },
         { name: "price_mid", query: withFilters(baseQuery, { minPrice: roundPrice(prior * 0.9), maxPrice: roundPrice(prior * 1.25) }), sort: { price: "asc" } },
         { name: "price_high", query: withFilters(baseQuery, { minPrice: roundPrice(prior * 1.25) }), sort: { price: "asc" } }]
      : [{ name: "price_asc", query: cloneObj(baseQuery), sort: { price: "asc" } }, { name: "newest", query: cloneObj(baseQuery), sort: { indexed: "desc" } }];
    if (!hasCorr) slices.push({ name: "clean_newest", query: withFilters(baseQuery, { corrupted: "false" }), sort: { indexed: "desc" } }, { name: "corrupted_newest", query: withFilters(baseQuery, { corrupted: "true" }), sort: { indexed: "desc" } });
    else if (hasPrior) slices.push({ name: "newest", query: cloneObj(baseQuery), sort: { indexed: "desc" } });
    return slices;
  }

  function normalizeItem(raw, defaultItemCap) {
    if (!raw || typeof raw !== "object") return null;
    const searchId = typeof raw.searchId === "string" ? raw.searchId.trim() : "";
    const id = (typeof raw.id === "string" && raw.id.trim()) || searchId || `${raw.league || "poe2"}:${raw.itemName || Date.now()}`;
    const valid = new Set(["queued", "running", "done", "paused", "error"]);
    const prior = Number(raw.priorExalt);
    return {
      id, searchId, urlSearchId: typeof raw.urlSearchId === "string" ? raw.urlSearchId : "",
      itemName: typeof raw.itemName === "string" && raw.itemName.trim() ? raw.itemName.trim() : searchId || id,
      league: typeof raw.league === "string" ? raw.league : "",
      origin: typeof raw.origin === "string" && raw.origin ? raw.origin : "https://www.pathofexile.com",
      apiPrefix: raw.apiPrefix === "/api/trade" ? "/api/trade" : "/api/trade2",
      searchEndpointUrl: typeof raw.searchEndpointUrl === "string" ? raw.searchEndpointUrl : "",
      searchUrl: typeof raw.searchUrl === "string" ? raw.searchUrl : "",
      baseQuery: cloneObj(raw.baseQuery),
      priorExalt: Number.isFinite(prior) && prior > 0 ? prior : null,
      itemCap: clampCap(raw.itemCap, MAX_ITEM_CAP, defaultItemCap),
      status: valid.has(raw.status) ? raw.status : "queued",
      fetched: Math.max(0, Number(raw.fetched) || 0), skipped: Math.max(0, Number(raw.skipped) || 0),
      slicesDone: Math.max(0, Number(raw.slicesDone) || 0), slicesTotal: Math.max(0, Number(raw.slicesTotal) || 0),
      lastError: raw.lastError ? String(raw.lastError).slice(0, 240) : null,
      lastRunAt: typeof raw.lastRunAt === "number" ? raw.lastRunAt : null,
    };
  }

  function createGatherQueue(opts = {}) {
    const ext = root.browser || root.chrome || null;
    const rl = getMod("FloorWatchRateLimit", "../ratelimit.js"), boot = getMod("FloorWatchBootstrapper", "../bootstrapper.js"), c = getMod("FloorWatchConstants", "./constants.js");
    const pacer = opts.pacer || (rl?.getSharedPacer ? rl.getSharedPacer() : null);
    const activeUrls = opts.activeBootstrapUrls || boot?.activeBootstrapUrls || null;
    const searchClient = opts.searchClient || null, hasCustomFetch = typeof opts.fetchFn === "function";
    const doFetch = hasCustomFetch ? opts.fetchFn : (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    const logger = opts.logger || root.FloorWatchLogger || null;
    const storage = opts.storage !== undefined ? opts.storage : (ext?.storage?.local || null);
    const backendUrl = typeof opts.backendUrl === "string" ? opts.backendUrl : (c?.BACKEND_BASE_URL || "http://127.0.0.1:8787");
    const onUpdate = typeof opts.onUpdate === "function" ? opts.onUpdate : null;
    const nowFn = typeof opts.now === "function" ? opts.now : () => Date.now();
    const recentTtlMs = Number.isFinite(Number(opts.recentTtlMs)) && Number(opts.recentTtlMs) >= 0 ? Number(opts.recentTtlMs) : DEFAULT_RECENT_TTL_MS;

    let perItemCap = clampCap(opts.perItemCap, MAX_ITEM_CAP, DEFAULT_ITEM_CAP), perRunCap = clampCap(opts.perRunCap, Number.MAX_SAFE_INTEGER, DEFAULT_RUN_CAP);
    let items = [], running = false, paused = false, pauseReason = null, runFetched = 0, runSkipped = 0;
    const recentlyFetchedIds = new Map();

    const log = (lvl, msg, meta, sid) => { if (logger?.[lvl]) logger[lvl]("gather_queue", msg, meta, sid || null); };
    const pruneRecent = () => { const cut = nowFn() - recentTtlMs; for (const [k, ts] of recentlyFetchedIds.entries()) if (ts <= cut) recentlyFetchedIds.delete(k); };
    const getSnapshot = () => { pruneRecent(); return { running, paused, pauseReason, perItemCap, perRunCap, runFetched, runSkipped, recentCacheSize: recentlyFetchedIds.size, items: items.map((it) => ({ ...it })) }; };
    const emit = () => { if (onUpdate) try { onUpdate(getSnapshot()); } catch (_) {} };
    const persist = async () => { if (storage?.set) try { await storage.set({ [STORAGE_KEY]: items.map((it) => ({ ...it, baseQuery: cloneObj(it.baseQuery) })) }); } catch (_) {} };
    const withTimeout = (ms) => { const ctrl = typeof AbortController === "function" ? new AbortController() : null; const timer = ctrl ? setTimeout(() => ctrl.abort(), ms) : null; return { signal: ctrl?.signal, done: () => { if (timer !== null) clearTimeout(timer); } }; };

    async function load() {
      if (!storage?.get) return items.length;
      try {
        const data = await storage.get([STORAGE_KEY]);
        items = (Array.isArray(data?.[STORAGE_KEY]) ? data[STORAGE_KEY] : []).map((r) => { const n = normalizeItem(r, perItemCap); if (n?.status === "running") n.status = "queued"; return n; }).filter(Boolean);
        emit();
      } catch (_) {}
      return items.length;
    }

    function enqueue(raw) {
      const norm = normalizeItem(raw, perItemCap);
      if (!norm) return null;
      const ex = items.find((it) => it.id === norm.id);
      if (ex) {
        if (norm.baseQuery) ex.baseQuery = norm.baseQuery;
        if (norm.priorExalt) ex.priorExalt = norm.priorExalt;
        if (raw.itemCap) ex.itemCap = norm.itemCap;
        if (["done", "error", "paused"].includes(ex.status)) { ex.status = "queued"; ex.lastError = null; }
        persist(); emit(); return { ...ex };
      }
      items.push(norm); persist(); emit(); return { ...norm };
    }

    function remove(id) { const n = items.length; items = items.filter((it) => it.id !== id); if (items.length !== n) { persist(); emit(); return true; } return false; }
    function clearCompleted() { const n = items.length; items = items.filter((it) => it.status !== "done"); if (items.length !== n) { persist(); emit(); } return n - items.length; }
    function setCaps(next = {}) {
      if (next.perItemCap !== undefined) perItemCap = clampCap(next.perItemCap, MAX_ITEM_CAP, perItemCap);
      if (next.perRunCap !== undefined) perRunCap = clampCap(next.perRunCap, Number.MAX_SAFE_INTEGER, perRunCap);
      emit();
    }

    function triggerPause(reason, item, waitMs = 0, sliceName = "") {
      paused = true; pauseReason = reason || "paused";
      if (item && item.status === "running") { item.status = "paused"; item.lastError = `Paused: ${pauseReason}${waitMs > 0 ? ` (wait ${waitMs}ms)` : ""}`; }
      log("warn", `Gather queue paused: ${pauseReason}`, { slice: sliceName, skipped: item ? item.skipped : runSkipped, waitMs, reason: pauseReason }, item?.searchId);
      persist(); emit();
    }
    const pause = (reason = "user_paused") => triggerPause(reason, items.find((it) => it.status === "running") || null, 0, "");

    async function doSearchPost(item, queryObj, sortObj, winningCand, statusOut) {
      const client = searchClient || (!hasCustomFetch ? root.FloorWatchSearchClient : null);
      if (client?.postTradeSearchQuery) return client.postTradeSearchQuery(item, queryObj, sortObj, winningCand, statusOut, pacer);
      if (!doFetch || !item.league) return null;
      const d = getMod("FloorWatchDomains", "./domains.js");
      const cands = d?.buildPostSearchCandidates ? d.buildPostSearchCandidates(item, winningCand) : [{ origin: item.origin, apiPrefix: item.apiPrefix, url: `${item.origin}${item.apiPrefix}/search/poe2/${encodeURIComponent(item.league)}` }];
      const body = JSON.stringify({ query: queryObj, sort: sortObj || { price: "asc" } });
      for (const cand of cands) {
        if (pacer?.waitNext) await pacer.waitNext({ isCancelled: () => paused });
        if (paused) return null;
        if (activeUrls) activeUrls.add(cand.url);
        const t = withTimeout(SEARCH_TIMEOUT_MS);
        try {
          const resp = await doFetch(cand.url, { method: "POST", credentials: "include", body, headers: { "Content-Type": "application/json", Accept: "application/json", "X-Requested-With": "XMLHttpRequest" }, ...(t.signal ? { signal: t.signal } : {}) });
          const pace = pacer?.recordResponse ? pacer.recordResponse(resp.status, resp.headers) : { delayMs: 0 };
          if (resp.status === 429 || hasActivePenalty(resp.headers)) {
            if (statusOut) Object.assign(statusOut, { rateLimited: true, status: resp.status, waitMs: pace.delayMs || 0, reason: resp.status === 429 ? "rate_limited_429" : "active_penalty" });
            return null;
          }
          if (!resp.ok) continue;
          const json = await resp.json().catch(() => null);
          if (json && Array.isArray(json.result)) return { searchId: (typeof json.id === "string" && json.id) || item.searchId, origin: cand.origin, apiPrefix: cand.apiPrefix, searchEndpointUrl: cand.url, resultIds: json.result.filter((id) => typeof id === "string" && id.length > 0), total: typeof json.total === "number" ? json.total : json.result.length };
        } catch (err) { log("warn", "Queue search POST error", { error: err instanceof Error ? err.message : String(err) }, item.searchId); }
        finally { t.done(); if (activeUrls) activeUrls.delete(cand.url); }
      }
      return null;
    }

    async function fetchBatch(item, ids, queryId, sliceName) {
      const url = `${item.origin}${item.apiPrefix}/fetch/${ids.join(",")}?query=${encodeURIComponent(queryId || item.searchId || "")}`;
      if (pacer?.waitNext) await pacer.waitNext({ isCancelled: () => paused });
      if (paused) return { ok: false, paused: true };
      if (activeUrls) activeUrls.add(url);
      const t = withTimeout(SEARCH_TIMEOUT_MS);
      try {
        const resp = await doFetch(url, { credentials: "include", ...(t.signal ? { signal: t.signal } : {}) });
        const pace = pacer?.recordResponse ? pacer.recordResponse(resp.status, resp.headers) : { delayMs: 0 };
        if (resp.status === 429 || hasActivePenalty(resp.headers)) {
          const reason = resp.status === 429 ? "rate_limited_429" : "active_penalty";
          triggerPause(reason, item, pace.delayMs || 0, sliceName);
          return { ok: false, rateLimited: true, pauseReason: reason, waitMs: pace.delayMs || 0 };
        }
        if (!resp.ok) return { ok: false, status: resp.status, error: `HTTP ${resp.status}` };
        const json = await resp.json().catch(() => null), ts = nowFn();
        for (const id of ids) recentlyFetchedIds.set(id, ts);
        return { ok: true, items: Array.isArray(json?.result) ? json.result : [], waitMs: pace.delayMs || 0 };
      } catch (err) { return { ok: false, error: err instanceof Error ? err.message : String(err) }; }
      finally { t.done(); if (activeUrls) activeUrls.delete(url); }
    }

    async function uploadGathered(item, collected, trackingIds, resultTotal) {
      if (!backendUrl || !doFetch || collected.length === 0) return;
      const t = withTimeout(BACKEND_TIMEOUT_MS);
      try {
        const resp = await doFetch(`${backendUrl}/api/watchlists/bootstrap`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ search_id: item.searchId || item.id, label: item.itemName, league: item.league, search_url: item.searchUrl || `${item.origin}/trade2/search/poe2/${encodeURIComponent(item.league)}/${encodeURIComponent(item.searchId || item.id)}`, instant_buyout_only: true, items: collected, all_result_ids: trackingIds, result_total: typeof resultTotal === "number" ? resultTotal : null }),
          ...(t.signal ? { signal: t.signal } : {}),
        });
        if (!resp?.ok) log("warn", `Queue upload HTTP ${resp ? resp.status : 0}`, { count: collected.length }, item.searchId);
      } catch (err) { log("warn", "Queue upload failed", { error: err instanceof Error ? err.message : String(err) }, item.searchId); }
      finally { t.done(); }
    }

    async function executeSlice(item, slice, remainingBudget, winningCand, collected, seenCollected) {
      pruneRecent();
      const statusOut = { rateLimited: false, status: 0, waitMs: 0, reason: "" };
      const res = slice.query ? await doSearchPost(item, slice.query, slice.sort, winningCand, statusOut) : null;
      if (statusOut.rateLimited) {
        const waitMs = statusOut.waitMs || pacer?.lastDelayMs || 0;
        const reason = statusOut.reason || pacer?.lastReason || "rate_limited_429";
        triggerPause(reason, item, waitMs, slice.name);
        return { ok: false, rateLimited: true, pauseReason: reason, waitMs, fetched: 0, skipped: 0 };
      }
      if (!res?.resultIds?.length) return { ok: true, fetched: 0, skipped: 0, winningCand, resultIds: [], total: null };
      const nextCand = res.searchEndpointUrl ? { origin: res.origin, apiPrefix: res.apiPrefix, url: res.searchEndpointUrl } : winningCand;
      if (res.origin) item.origin = res.origin;
      if (res.apiPrefix) item.apiPrefix = res.apiPrefix;
      const freshIds = [];
      let skipped = 0;
      for (const id of res.resultIds) { if (recentlyFetchedIds.has(id) || seenCollected.has(id)) skipped += 1; else freshIds.push(id); }
      const targetIds = freshIds.slice(0, Math.max(0, remainingBudget));
      let fetched = 0, totalWaitMs = 0;
      for (let i = 0; i < targetIds.length && !paused; i += CHUNK_SIZE) {
        const batch = await fetchBatch(item, targetIds.slice(i, i + CHUNK_SIZE), res.searchId || item.searchId, slice.name);
        if (batch.rateLimited) return { ok: false, rateLimited: true, pauseReason: batch.pauseReason, waitMs: batch.waitMs, fetched, skipped };
        if (!batch.ok) { item.lastError = batch.error || "Fetch failed"; break; }
        totalWaitMs += batch.waitMs || 0;
        for (const entry of batch.items) {
          if (!entry || typeof entry !== "object") continue;
          const eid = typeof entry.id === "string" ? entry.id : "";
          if (eid && seenCollected.has(eid)) continue;
          if (eid) seenCollected.add(eid);
          collected.push(entry); fetched += 1;
        }
      }
      item.fetched += fetched; item.skipped += skipped; runFetched += fetched; runSkipped += skipped;
      log("info", `Slice ${slice.name}: +${fetched} fetched, ${skipped} skipped`, { slice: slice.name, fetched, skipped, waitMs: totalWaitMs }, item.searchId);
      return { ok: true, fetched, skipped, winningCand: nextCand, resultIds: res.resultIds, total: res.total };
    }

    async function runItem(item) {
      const slices = buildMultiBandSlices(item.baseQuery, item.priorExalt);
      Object.assign(item, { status: "running", slicesDone: 0, slicesTotal: slices.length, lastError: null, lastRunAt: nowFn() });
      emit();
      const collected = [], seenCollected = new Set();
      let winningCand = item.searchEndpointUrl ? { origin: item.origin, apiPrefix: item.apiPrefix, url: item.searchEndpointUrl } : null;
      let trackingIds = [], resultTotal = null;
      const itemLimit = Math.min(item.itemCap, perItemCap);
      for (let i = 0; i < slices.length && !paused; i += 1) {
        const budget = Math.min(itemLimit - collected.length, perRunCap - runFetched);
        if (budget <= 0) break;
        const out = await executeSlice(item, slices[i], budget, winningCand, collected, seenCollected);
        if (out.rateLimited) return out;
        if (out.winningCand) winningCand = out.winningCand;
        if (!trackingIds.length && out.resultIds?.length) { trackingIds = out.resultIds; resultTotal = out.total; }
        item.slicesDone = i + 1; emit();
      }
      if (!paused) { await uploadGathered(item, collected, trackingIds, resultTotal); item.status = "done"; }
      await persist(); emit();
      return { ok: !paused, fetched: collected.length, skipped: item.skipped };
    }

    async function runSingleSlice(target, { sliceName = "newest", cap = 40 } = {}) {
      if (paused) return { ok: false, rateLimited: pauseReason === "rate_limited_429" || pauseReason === "active_penalty", pauseReason, skipped: true };
      const item = items.find((it) => it.id === target?.id) || normalizeItem(target, perItemCap);
      if (!item?.baseQuery) return { ok: false, skipped: true, error: "No baseQuery for sweep slice." };
      const collected = [];
      const out = await executeSlice(item, { name: sliceName, query: cloneObj(item.baseQuery), sort: sliceName === "price_asc" ? { price: "asc" } : { indexed: "desc" } }, Math.min(clampCap(cap, MAX_ITEM_CAP, 40), perItemCap), null, collected, new Set());
      if (out.rateLimited) return out;
      if (collected.length > 0) await uploadGathered(item, collected, out.resultIds || [], out.total);
      item.lastRunAt = nowFn(); await persist(); emit();
      return { ok: true, fetched: out.fetched, skipped: out.skipped };
    }

    async function start() {
      if (running) return getSnapshot();
      running = true; paused = false; pauseReason = null; runFetched = 0; runSkipped = 0; emit();
      try {
        for (const item of items) {
          if (paused) break;
          if (runFetched >= perRunCap) { triggerPause("run_cap_reached", null, 0, ""); break; }
          if (item.status === "queued") await runItem(item);
        }
      } finally { running = false; await persist(); emit(); }
      return getSnapshot();
    }

    async function resume() {
      paused = false; pauseReason = null;
      for (const it of items) if (it.status === "paused") { it.status = "queued"; it.lastError = null; }
      return start();
    }

    return { load, enqueue, remove, clearCompleted, start, pause, resume, runSingleSlice, setCaps, getSnapshot };
  }

  const api = { STORAGE_KEY, DEFAULT_ITEM_CAP, MAX_ITEM_CAP, DEFAULT_RUN_CAP, DEFAULT_RECENT_TTL_MS, buildMultiBandSlices, hasActivePenalty, createGatherQueue };
  root.FloorWatchGatherQueue = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
