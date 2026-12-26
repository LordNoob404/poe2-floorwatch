(function (root) {
  "use strict";

  const STORAGE_KEY = "floorwatch_periodic_sweep";
  const DEFAULT_INTERVAL_MIN = 45;
  const MIN_INTERVAL_MIN = 30;
  const MAX_INTERVAL_MIN = 120;
  const DEFAULT_NEWEST_CAP = 40;
  const MAX_VERIFY_BATCH = 20;
  const HEALTH_TIMEOUT_MS = 3000;

  const getConst = () => root.FloorWatchConstants || (typeof require === "function" ? require("./constants.js") : null);
  const getRL = () => root.FloorWatchRateLimit || (typeof require === "function" ? require("../ratelimit.js") : null);
  const clampInterval = (m, fb = DEFAULT_INTERVAL_MIN) => (Number.isFinite(Number(m)) ? Math.max(MIN_INTERVAL_MIN, Math.min(MAX_INTERVAL_MIN, Math.round(Number(m)))) : fb);
  const isRateLimited = (r) => Boolean(r && (r.rateLimited === true || r.status === 429 || r.pauseReason === "rate_limited_429" || r.pauseReason === "active_penalty"));

  function hasActivePenalty(headers) {
    const rl = getRL();
    if (!rl || typeof rl.parseRateLimitHeaders !== "function" || !headers) return false;
    try {
      const p = rl.parseRateLimitHeaders(headers);
      return [...(p.ipState || []), ...(p.accountState || [])].some((s) => s.activePenaltySec > 0);
    } catch (_) { return false; }
  }

  function createPeriodicSweep(opts = {}) {
    const ext = root.browser || root.chrome || null;
    const c = getConst();
    const queue = opts.queue || null;
    const soldVerifier = opts.soldVerifier || root.FloorWatchSoldVerifier || null;
    const pacer = opts.pacer || null;
    const logger = opts.logger || root.FloorWatchLogger || null;
    const backendUrl = typeof opts.backendUrl === "string" ? opts.backendUrl : ((c && c.BACKEND_BASE_URL) || "http://127.0.0.1:8787");
    const doFetch = typeof opts.fetchFn === "function" ? opts.fetchFn : (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    const storage = opts.storage !== undefined ? opts.storage : (ext?.storage?.local || null);
    const onUpdate = typeof opts.onUpdate === "function" ? opts.onUpdate : null;
    const nowFn = typeof opts.now === "function" ? opts.now : () => Date.now();
    const newestCap = Number.isFinite(Number(opts.newestCap)) && Number(opts.newestCap) > 0 ? Math.min(100, Math.floor(Number(opts.newestCap))) : DEFAULT_NEWEST_CAP;
    const verifyBatch = Number.isFinite(Number(opts.verifyBatch)) && Number(opts.verifyBatch) > 0 ? Math.min(MAX_VERIFY_BATCH, Math.floor(Number(opts.verifyBatch))) : MAX_VERIFY_BATCH;

    // OFF by default — explicit user opt-in only.
    let enabled = false;
    let intervalMinutes = clampInterval(opts.intervalMinutes, DEFAULT_INTERVAL_MIN);
    let running = false, pausedReason = null, lastRunAt = null, lastStatus = "idle", lastSummary = null, timer = null;

    const log = (lvl, msg, meta) => { if (logger && typeof logger[lvl] === "function") logger[lvl]("periodic_sweep", msg, meta, null); };
    const getSnapshot = () => ({ enabled, intervalMinutes, running, pausedReason, lastRunAt, lastStatus, lastSummary });
    const emit = () => { if (onUpdate) try { onUpdate(getSnapshot()); } catch (_) {} };
    const persist = async () => { if (storage?.set) try { await storage.set({ [STORAGE_KEY]: { enabled, intervalMinutes, pausedReason } }); } catch (_) {} };
    const stopTimer = () => { if (timer !== null) { clearInterval(timer); timer = null; } };
    const startTimer = () => {
      stopTimer();
      if (!enabled) return;
      timer = setInterval(() => { runTick().catch(() => {}); }, intervalMinutes * 60 * 1000);
      if (timer && typeof timer.unref === "function") timer.unref();
    };

    async function pause(reason = "rate_limited_429") {
      enabled = false; pausedReason = reason; lastStatus = "paused";
      stopTimer();
      log("warn", `Periodic sweep disabled/paused: ${reason}`, { reason });
      await persist(); emit();
    }

    async function load() {
      if (!storage?.get) return getSnapshot();
      try {
        const saved = (await storage.get([STORAGE_KEY]))?.[STORAGE_KEY];
        if (saved && typeof saved === "object") {
          intervalMinutes = clampInterval(saved.intervalMinutes, intervalMinutes);
          enabled = saved.enabled === true;
          pausedReason = typeof saved.pausedReason === "string" ? saved.pausedReason : null;
          if (enabled) startTimer();
          emit();
        }
      } catch (_) {}
      return getSnapshot();
    }

    async function configure(next = {}) {
      if (next.intervalMinutes !== undefined) intervalMinutes = clampInterval(next.intervalMinutes, intervalMinutes);
      if (next.enabled !== undefined) {
        enabled = Boolean(next.enabled);
        if (enabled) { pausedReason = null; lastStatus = "idle"; startTimer(); log("info", `Periodic sweep enabled (${intervalMinutes}m)`, { intervalMinutes }); }
        else { stopTimer(); lastStatus = "idle"; log("info", "Periodic sweep disabled", {}); }
      } else if (enabled) startTimer();
      await persist(); emit();
      return getSnapshot();
    }

    async function checkBackendHealth() {
      if (!doFetch || !backendUrl) return false;
      const ctrl = typeof AbortController === "function" ? new AbortController() : null;
      const t = ctrl ? setTimeout(() => ctrl.abort(), HEALTH_TIMEOUT_MS) : null;
      try {
        const resp = await doFetch(`${backendUrl}/api/health`, { method: "GET", headers: { Accept: "application/json" }, ...(ctrl ? { signal: ctrl.signal } : {}) });
        return Boolean(resp && resp.ok);
      } catch (_) { return false; } finally { if (t !== null) clearTimeout(t); }
    }

    async function runTick() {
      if (!enabled) return { skipped: true, reason: "disabled" };
      if (running) return { skipped: true, reason: "already_running" };
      running = true; emit();
      try {
        if (!(await checkBackendHealth())) {
          lastStatus = "backend_offline"; lastRunAt = nowFn(); lastSummary = "Skipped: backend offline";
          log("info", "Periodic sweep skipped: backend offline", {});
          return { skipped: true, reason: "backend_offline" };
        }
        const qSnap = queue?.getSnapshot ? queue.getSnapshot() : { items: [] };
        if (qSnap.paused && (qSnap.pauseReason === "rate_limited_429" || qSnap.pauseReason === "active_penalty")) {
          await pause(qSnap.pauseReason);
          return { paused: true, rateLimited: true, reason: qSnap.pauseReason };
        }
        const targets = (qSnap.items || []).filter((it) => it && it.status !== "running" && it.status !== "error");
        let gathered = 0, verified = 0;
        for (const item of targets) {
          if (queue?.runSingleSlice && item.baseQuery) {
            const gRes = await queue.runSingleSlice(item, { sliceName: "newest", cap: newestCap });
            if (isRateLimited(gRes)) { await pause(gRes.pauseReason || "rate_limited_429"); return { paused: true, rateLimited: true, reason: gRes.pauseReason || "rate_limited_429" }; }
            gathered += Number(gRes?.fetched) || 0;
          }
          if (soldVerifier?.verifySoldListings && item.searchId) {
            const vRes = await soldVerifier.verifySoldListings({ searchId: item.searchId, origin: item.origin, apiPrefix: item.apiPrefix, limit: verifyBatch, fetchFn: doFetch, pacer, logger });
            if (isRateLimited(vRes) || hasActivePenalty(vRes?.headers)) { await pause("rate_limited_429"); return { paused: true, rateLimited: true, reason: "rate_limited_429" }; }
            verified += Number(vRes?.checked) || 0;
          }
        }
        lastRunAt = nowFn(); lastStatus = "ok"; lastSummary = `${targets.length} item(s): +${gathered} newest, ${verified} verified`;
        log("info", `Periodic sweep complete: ${lastSummary}`, { items: targets.length, gathered, verified });
        return { ok: true, items: targets.length, gathered, verified };
      } catch (err) {
        lastStatus = "error"; lastSummary = err instanceof Error ? err.message : String(err);
        log("warn", `Periodic sweep error: ${lastSummary}`, {});
        return { ok: false, error: lastSummary };
      } finally { running = false; emit(); }
    }

    return { load, configure, pause, runTick, checkBackendHealth, startTimer, stopTimer, getSnapshot };
  }

  const api = { STORAGE_KEY, DEFAULT_INTERVAL_MIN, MIN_INTERVAL_MIN, MAX_INTERVAL_MIN, DEFAULT_NEWEST_CAP, MAX_VERIFY_BATCH, clampInterval, createPeriodicSweep };
  root.FloorWatchPeriodicSweep = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
