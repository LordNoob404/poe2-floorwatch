(function (root) {
  "use strict";

  const MIN_DELAY_MS = 1250;

  function parseRuleHeader(headerValue) {
    if (typeof headerValue !== "string" || !headerValue.trim()) {
      return [];
    }
    const rules = [];
    for (const part of headerValue.split(",")) {
      const segments = part.trim().split(":");
      if (segments.length < 3) {
        continue;
      }
      const maxHits = Number(segments[0]);
      const periodSec = Number(segments[1]);
      const penaltySec = Number(segments[2]);
      if (
        !Number.isFinite(maxHits) ||
        !Number.isFinite(periodSec) ||
        !Number.isFinite(penaltySec) ||
        maxHits < 0 ||
        periodSec < 0 ||
        penaltySec < 0
      ) {
        continue;
      }
      rules.push({ maxHits, periodSec, penaltySec });
    }
    return rules;
  }

  function parseStateHeader(headerValue) {
    if (typeof headerValue !== "string" || !headerValue.trim()) {
      return [];
    }
    const states = [];
    for (const part of headerValue.split(",")) {
      const segments = part.trim().split(":");
      if (segments.length < 3) {
        continue;
      }
      const currentHits = Number(segments[0]);
      const periodSec = Number(segments[1]);
      const activePenaltySec = Number(segments[2]);
      if (
        !Number.isFinite(currentHits) ||
        !Number.isFinite(periodSec) ||
        !Number.isFinite(activePenaltySec) ||
        currentHits < 0 ||
        periodSec < 0 ||
        activePenaltySec < 0
      ) {
        continue;
      }
      states.push({ currentHits, periodSec, activePenaltySec });
    }
    return states;
  }

  function getHeader(headers, targetName) {
    if (!headers) {
      return null;
    }
    const lowerTarget = targetName.toLowerCase();

    if (typeof headers.get === "function") {
      const val = headers.get(targetName);
      if (val !== null && val !== undefined) {
        return val;
      }
      const lowerVal = headers.get(lowerTarget);
      return lowerVal !== undefined ? lowerVal : null;
    }

    if (Array.isArray(headers)) {
      for (const entry of headers) {
        if (entry && typeof entry.name === "string" && entry.name.toLowerCase() === lowerTarget) {
          return entry.value ?? null;
        }
      }
      return null;
    }

    if (typeof headers === "object") {
      for (const key of Object.keys(headers)) {
        if (key.toLowerCase() === lowerTarget) {
          const val = headers[key];
          return val !== undefined ? val : null;
        }
      }
    }

    return null;
  }

  function parseRetryAfterSec(value) {
    if (value === null || value === undefined || value === "") {
      return 0;
    }
    const asNumber = Number(String(value).trim());
    if (Number.isFinite(asNumber) && asNumber >= 0) {
      return asNumber;
    }
    const asDate = Date.parse(String(value));
    if (Number.isFinite(asDate)) {
      return Math.max(0, Math.ceil((asDate - Date.now()) / 1000));
    }
    return 0;
  }

  function parseRateLimitHeaders(headers) {
    return {
      ipRules: parseRuleHeader(getHeader(headers, "X-Rate-Limit-Ip")),
      ipState: parseStateHeader(getHeader(headers, "X-Rate-Limit-Ip-State")),
      accountRules: parseRuleHeader(getHeader(headers, "X-Rate-Limit-Account")),
      accountState: parseStateHeader(getHeader(headers, "X-Rate-Limit-Account-State")),
      retryAfterSec: parseRetryAfterSec(getHeader(headers, "Retry-After")),
    };
  }

  function inspectBucketGroup(rules, states) {
    let nearLimitDelayMs = 0;
    let maxActivePenaltySec = 0;

    for (let i = 0; i < states.length; i += 1) {
      const state = states[i];
      if (!state) {
        continue;
      }
      if (state.activePenaltySec > maxActivePenaltySec) {
        maxActivePenaltySec = state.activePenaltySec;
      }

      let rule = rules[i];
      if (!rule || rule.periodSec !== state.periodSec) {
        const matched = rules.find((r) => r.periodSec === state.periodSec);
        if (matched) {
          rule = matched;
        }
      }

      if (rule && rule.maxHits > 0 && state.currentHits >= rule.maxHits - 1) {
        const candidateMs = state.periodSec * 1000 + 500;
        if (candidateMs > nearLimitDelayMs) {
          nearLimitDelayMs = candidateMs;
        }
      }
    }

    return { nearLimitDelayMs, maxActivePenaltySec };
  }

  function computeDelayMs({ status = 200, headers = null, nowMs = Date.now(), lastRequestMs = null } = {}) {
    const parsed = parseRateLimitHeaders(headers);
    const rateLimited = status === 429;

    const minDelayRemaining =
      typeof lastRequestMs === "number" && Number.isFinite(lastRequestMs) && lastRequestMs > 0
        ? Math.max(0, MIN_DELAY_MS - Math.max(0, nowMs - lastRequestMs))
        : MIN_DELAY_MS;

    const ipCheck = inspectBucketGroup(parsed.ipRules, parsed.ipState);
    const accountCheck = inspectBucketGroup(parsed.accountRules, parsed.accountState);

    const nearLimitDelayMs = Math.max(ipCheck.nearLimitDelayMs, accountCheck.nearLimitDelayMs);
    const maxActivePenaltySec = Math.max(ipCheck.maxActivePenaltySec, accountCheck.maxActivePenaltySec);

    let penaltyDelayMs = 0;
    let hasPenalty = false;
    if (rateLimited || maxActivePenaltySec > 0) {
      hasPenalty = true;
      const waitSec = Math.max(parsed.retryAfterSec, maxActivePenaltySec);
      penaltyDelayMs = waitSec * 1000 + 2000;
    }

    let delayMs = minDelayRemaining;
    let reason = "min_delay";

    if (nearLimitDelayMs > delayMs) {
      delayMs = nearLimitDelayMs;
      reason = "near_limit";
    }

    if (hasPenalty && penaltyDelayMs >= delayMs) {
      delayMs = penaltyDelayMs;
      reason = rateLimited ? "rate_limited_429" : "active_penalty";
    }

    return {
      delayMs,
      reason,
      rateLimited,
    };
  }

  class RateLimitPacer {
    constructor(options = {}) {
      this.sleep =
        typeof options.sleep === "function"
          ? options.sleep
          : (ms) => new Promise((resolve) => setTimeout(resolve, ms));
      this.now = typeof options.now === "function" ? options.now : () => Date.now();
      this.minDelayMs =
        typeof options.minDelayMs === "number" && options.minDelayMs >= 0
          ? options.minDelayMs
          : MIN_DELAY_MS;
      this._queue = Promise.resolve();
      this.reset();
    }

    reset() {
      this.lastRequestMs = 0;
      this.nextAllowedMs = 0;
      this.total429s = 0;
      this.consecutive429s = 0;
      this.lastDelayMs = 0;
      this.lastReason = "init";
    }

    resetRunCounters() {
      this.total429s = 0;
      this.consecutive429s = 0;
    }

    recordResponse(status, headers) {
      const nowMs = this.now();

      if (status === 429) {
        this.total429s += 1;
        this.consecutive429s += 1;
      } else {
        this.consecutive429s = 0;
      }

      const computed = computeDelayMs({
        status,
        headers,
        nowMs,
        lastRequestMs: this.lastRequestMs > 0 ? this.lastRequestMs : nowMs,
      });

      this.lastDelayMs = computed.delayMs;
      this.lastReason = computed.reason;
      this.nextAllowedMs = Math.max(this.nextAllowedMs, nowMs + computed.delayMs);

      const abort = this.total429s >= 2;
      const error = abort
        ? "Aborted after receiving 2 HTTP 429 rate-limit responses in one run."
        : null;

      return {
        delayMs: computed.delayMs,
        reason: computed.reason,
        abort,
        error,
      };
    }

    waitNext(options = {}) {
      const isCancelled =
        options && typeof options.isCancelled === "function" ? options.isCancelled : null;

      const sleepFor = async (ms) => {
        if (ms <= 0) return true;
        if (!isCancelled) {
          await this.sleep(ms);
          return true;
        }
        let remaining = ms;
        while (remaining > 0) {
          if (isCancelled()) return false;
          const step = Math.min(100, remaining);
          await this.sleep(step);
          remaining = Math.max(0, remaining - step);
        }
        return !isCancelled();
      };

      const run = async () => {
        if (isCancelled && isCancelled()) return 0;
        let totalWaited = 0;
        const nowMs = this.now();
        let observedNext = this.nextAllowedMs;
        const floorWait =
          this.lastRequestMs > 0
            ? Math.max(0, this.minDelayMs - Math.max(0, nowMs - this.lastRequestMs))
            : 0;
        const scheduledWait = Math.max(0, observedNext - nowMs);
        const firstWait = Math.max(floorWait, scheduledWait);

        if (firstWait > 0) {
          if (!(await sleepFor(firstWait))) return 0;
          totalWaited += firstWait;
        }

        // Honor any penalty recorded by an in-flight response while this waiter slept.
        while (this.nextAllowedMs > observedNext) {
          const extra = Math.max(0, this.nextAllowedMs - Math.max(this.now(), observedNext));
          observedNext = this.nextAllowedMs;
          if (extra > 0) {
            if (!(await sleepFor(extra))) return 0;
            totalWaited += extra;
          }
        }

        if (isCancelled && isCancelled()) return 0;
        this.lastRequestMs = this.now();
        return totalWaited;
      };

      const next = this._queue.then(run, run);
      this._queue = next.catch(() => {});
      return next;
    }
  }

  let sharedPacer = null;

  function getSharedPacer() {
    if (!sharedPacer) {
      sharedPacer = new RateLimitPacer();
    }
    return sharedPacer;
  }

  function resetSharedPacer() {
    sharedPacer = null;
  }

  const api = {
    MIN_DELAY_MS,
    parseRuleHeader,
    parseStateHeader,
    parseRateLimitHeaders,
    computeDelayMs,
    RateLimitPacer,
    getSharedPacer,
    resetSharedPacer,
  };

  root.FloorWatchRateLimit = api;

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : self);
