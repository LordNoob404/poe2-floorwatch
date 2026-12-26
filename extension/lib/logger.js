(function (root) {
  "use strict";

  const MAX_LOGS = 200;
  const MAX_BATCH = 100;
  const MAX_MSG_LEN = 500;
  const FLUSH_INTERVAL_MS = 5000;
  const FLUSH_TIMEOUT_MS = 3000;
  const STORAGE_KEY = "floorwatch_logs";

  const SENSITIVE_KEY_RE = /(hideout_token|whisper_token|poesessid|cookie|authorization|account)/i;
  const COOKIE_HDR_RE = /\b((?:set-)?cookie\s*:\s*)([^\r\n]+)/gi;
  const TEXT_KV_RE = /((?:hideout_token|whisper_token|poesessid|set-cookie|cookie|authorization)(?:["']?\s*[:=]\s*["']?))([^"'\s&,;}\]]+)/gi;
  const BEARER_RE = /\bBearer\s+[A-Za-z0-9._~+/=-]+/gi;
  const JWT_RE = /\bJWT\s+[A-Za-z0-9._~+/=-]+/gi;
  const JWT_TOKEN_RE = /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/g;
  const DISCRIM_RE = /#\d{4}\b/g;

  let logs = [];
  let pending = [];
  let flushTimer = null;
  let flushing = false;

  const getStore = () => {
    const ext = root.browser || root.chrome || null;
    return ext && ext.storage && ext.storage.local ? ext.storage.local : null;
  };
  const getBaseUrl = () => (root.FloorWatchConstants && root.FloorWatchConstants.BACKEND_BASE_URL) || "http://127.0.0.1:8787";

  function scrubText(value) {
    let text = typeof value === "string" ? value : value == null ? "" : String(value);
    text = text.replace(BEARER_RE, "Bearer [REDACTED]").replace(JWT_RE, "JWT [REDACTED]");
    text = text.replace(COOKIE_HDR_RE, "$1[REDACTED]").replace(JWT_TOKEN_RE, "[REDACTED]").replace(TEXT_KV_RE, "$1[REDACTED]").replace(DISCRIM_RE, "#[REDACTED]");
    return text.length > MAX_MSG_LEN ? `${text.slice(0, MAX_MSG_LEN - 3)}...` : text;
  }

  function scrubValue(val, depth, seen) {
    if (val == null || typeof val === "number" || typeof val === "boolean") return val;
    if (typeof val === "string") return scrubText(val);
    if (val instanceof Error) return { name: scrubText(val.name), message: scrubText(val.message) };
    if (depth >= 4 || typeof val !== "object") return "[TRUNCATED]";
    if (seen.has(val)) return "[CIRCULAR]";
    seen.add(val);
    if (Array.isArray(val)) return val.slice(0, 20).map((item) => scrubValue(item, depth + 1, seen));
    const out = {};
    for (const [k, v] of Object.entries(val)) {
      out[k] = SENSITIVE_KEY_RE.test(k) ? "[REDACTED]" : scrubValue(v, depth + 1, seen);
    }
    return out;
  }

  function scrubMeta(obj) {
    if (!obj || typeof obj !== "object") return {};
    const cleaned = scrubValue(obj, 0, new WeakSet());
    return cleaned && typeof cleaned === "object" && !Array.isArray(cleaned) ? cleaned : {};
  }

  function persistBestEffort() {
    const store = getStore();
    if (!store || typeof store.set !== "function") return;
    try {
      const p = store.set({ [STORAGE_KEY]: logs.slice(-MAX_LOGS) });
      if (p && typeof p.catch === "function") p.catch(() => {});
    } catch (_) {}
  }

  function stopFlushTimer() {
    if (flushTimer !== null) {
      clearInterval(flushTimer);
      flushTimer = null;
    }
  }

  function ensureFlushTimer() {
    if (flushTimer !== null) return;
    flushTimer = setInterval(() => { if (pending.length > 0) flush().catch(() => {}); }, FLUSH_INTERVAL_MS);
    if (flushTimer && typeof flushTimer.unref === "function") flushTimer.unref();
  }

  async function flush() {
    if (flushing || pending.length === 0) return { ok: true, sent: 0 };
    const fetchImpl = typeof root.fetch === "function" ? root.fetch : null;
    if (!fetchImpl) return { ok: false, sent: 0 };
    flushing = true;
    const batch = pending.slice(0, MAX_BATCH);
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), FLUSH_TIMEOUT_MS) : null;
    try {
      const opts = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ entries: batch }) };
      if (controller) opts.signal = controller.signal;
      const resp = await fetchImpl(`${getBaseUrl()}/api/logs`, opts);
      if (resp && resp.ok) {
        pending.splice(0, batch.length);
        return { ok: true, sent: batch.length };
      }
      if (resp && (resp.status === 400 || resp.status === 404 || resp.status === 422)) pending.splice(0, batch.length);
      return { ok: false, sent: 0 };
    } catch (_) {
      return { ok: false, sent: 0 };
    } finally {
      if (timer !== null) clearTimeout(timer);
      flushing = false;
    }
  }

  function normalizeEntry(e, levelFallback) {
    const allowed = e.level === "error" || e.level === "warn" || e.level === "warning" || e.level === "debug";
    return {
      ts: typeof e.ts === "string" ? e.ts : new Date().toISOString(),
      level: allowed ? e.level : levelFallback,
      scope: scrubText(e.scope || "general").slice(0, 64),
      search_id: e.search_id ? scrubText(String(e.search_id)).slice(0, 128) : null,
      message: scrubText(e.message),
      meta: scrubMeta(e.meta),
    };
  }

  function record(level, scope, msg, meta, searchId) {
    const entry = normalizeEntry({ ts: new Date().toISOString(), level, scope, search_id: searchId, message: msg, meta }, "info");
    logs.push(entry);
    if (logs.length > MAX_LOGS) logs.splice(0, logs.length - MAX_LOGS);
    pending.push(entry);
    if (pending.length > MAX_LOGS) pending.splice(0, pending.length - MAX_LOGS);
    persistBestEffort();
    ensureFlushTimer();
    if (level === "error") flush().catch(() => {});
    return entry;
  }

  const info = (scope, msg, meta, searchId) => record("info", scope, msg, meta, searchId);
  const warn = (scope, msg, meta, searchId) => record("warn", scope, msg, meta, searchId);
  const error = (scope, msg, meta, searchId) => record("error", scope, msg, meta, searchId);

  function getLogs(limit) {
    const n = typeof limit === "number" && Number.isFinite(limit) && limit > 0 ? Math.min(MAX_LOGS, Math.floor(limit)) : MAX_LOGS;
    return logs.slice(-n).map((e) => ({ ...e, meta: { ...(e.meta || {}) } }));
  }

  function clearLogs() {
    logs = [];
    pending = [];
    persistBestEffort();
  }

  async function loadFromStorage() {
    const store = getStore();
    if (!store || typeof store.get !== "function") return logs.length;
    try {
      const data = await store.get([STORAGE_KEY]);
      const saved = data && Array.isArray(data[STORAGE_KEY]) ? data[STORAGE_KEY] : [];
      logs = saved.slice(-MAX_LOGS).map((e) => normalizeEntry(e || {}, "info"));
    } catch (_) {}
    return logs.length;
  }

  function resetForTests() {
    stopFlushTimer();
    logs = [];
    pending = [];
    flushing = false;
  }

  const api = {
    MAX_LOGS, MAX_BATCH, FLUSH_INTERVAL_MS, STORAGE_KEY,
    info, warn, error, getLogs, clearLogs, flush,
    scrubText, scrubMeta, loadFromStorage, stopFlushTimer, resetForTests,
  };
  root.FloorWatchLogger = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
