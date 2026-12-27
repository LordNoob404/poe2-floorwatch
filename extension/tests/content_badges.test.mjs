import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const {
  formatBadgeText,
  formatTooltip,
  tierClass,
  applyBadges,
  scheduleSelectorMissCheck,
} = require("../content.js");

test("formatBadgeText includes tier discount, score, fit, net rune value, top %, and compact age", () => {
  const full = formatBadgeText({
    tier: 3,
    fx_status: "ok",
    discount_pct: 0.42,
    deal_score: 87.6,
    player_fit_score: 91.2,
    socketed_value_exalt: 12,
    net_price_exalt: 6.44,
    roll_top_pct: 0.6,
    listing_age_hours: 5 / 60,
  });
  assert.equal(full, "T3 -42% | Score 88 | Fit 91% | net 6.4 ex | Top 0.6% | 5m");

  const hoursHit = formatBadgeText({
    tier: 2,
    fx_status: "ok",
    discount_pct: -0.15,
    deal_score: 52.1,
    player_fit_score: 0,
    socketed_value_exalt: 20,
    net_price_exalt: 45.7,
    roll_top_pct: 12.4,
    listing_age_hours: 2.2,
  });
  assert.equal(hoursHit, "T2 +15% | Score 52 | Fit 0% | net 46 ex | Top 12% | 2h");

  const daysHit = formatBadgeText({
    tier: 1,
    fx_status: "ok",
    deal_score: 0,
    socketed_value_exalt: 0,
    net_price_exalt: 10,
    listing_age_hours: 72,
  });
  assert.equal(daysHit, "T1 | 3d");

  const clampedAge = formatBadgeText({
    tier: 0,
    fx_status: "ok",
    listing_age_hours: -3,
  });
  assert.equal(clampedAge, "T0 | 0m");

  const focusHit = formatBadgeText({
    tier: 3,
    fx_status: "ok",
    discount_pct: 0.45,
    roll_top_pct: 8.2,
    focus_mode_active: true,
  });
  assert.equal(focusHit, "T3 -45% | ◎ Top 8%");
  const focusTip = formatTooltip({ tier: 3, listed_raw: "10 ex", focus_mode_active: true });
  assert.ok(focusTip.includes("Focus Mode: active"));
});

test("formatBadgeText formats FX quarantine badge and stops early", () => {
  const text = formatBadgeText({
    tier: 0,
    fx_status: "quarantined",
    discount_pct: 0.5,
    deal_score: 99,
    player_fit_score: 95,
    socketed_value_exalt: 15,
    net_price_exalt: 3,
    roll_top_pct: 1,
    listing_age_hours: 1,
  });
  assert.equal(text, "T0 FX:quarantined");
});

test("formatTooltip enriches with player fit, desired roll, mins, socketed rune value, and net price", () => {
  const tip = formatTooltip({
    tier: 3,
    mode: "dual",
    listed_raw: "40 exalt",
    listed_exalt: 40,
    pareto_floor_exalt: 65,
    model_floor_exalt: 62,
    model_median_exalt: 75,
    snr_sigma: 2.4,
    deal_score: 88,
    player_fit_score: 92.4,
    desired_roll_top_pct: 3.5,
    meets_desired_mins: true,
    socketed_value_exalt: 15.5,
    net_price_exalt: 24.5,
    fee_gold: 12000,
    exalt_per_10k_gold: 20.4,
  });
  assert.ok(tip.includes("Pareto Floor: 65.0 ex"));
  assert.ok(tip.includes("Model Floor: 62.0 ex"));
  assert.ok(tip.includes("SNR: 2.4σ"));
  assert.ok(tip.includes("Gold Fee: 12,000 | Ex/10k Gold: 20.4"));
  assert.ok(tip.includes("Player Fit: 92%"));
  assert.ok(tip.includes("Desired Roll Top: 3.5%"));
  assert.ok(tip.includes("Meets Desired Mins: yes"));
  assert.ok(tip.includes("Socketed Rune Value: 15.5 ex"));
  assert.ok(tip.includes("Net Price: 24.5 ex"));

  const noMins = formatTooltip({
    tier: 1,
    listed_raw: "10 exalt",
    meets_desired_mins: false,
    socketed_value_exalt: 0,
    net_price_exalt: 10,
  });
  assert.ok(noMins.includes("Meets Desired Mins: no"));
  assert.ok(!noMins.includes("Socketed Rune Value:"));
  assert.ok(!noMins.includes("Net Price:"));
});

test("tierClass maps tiers accurately", () => {
  assert.equal(tierClass(4), "fw-t3");
  assert.equal(tierClass(3), "fw-t3");
  assert.equal(tierClass(2), "fw-t2");
  assert.equal(tierClass(1), "fw-t1");
  assert.equal(tierClass(0), "fw-t0");
});

test("scheduleSelectorMissCheck warns and emits CONTENT_SELECTOR_MISS after 2000ms and respects 60s throttle", async () => {
  const warnings = [];
  const messages = [];
  let clock = 100000;
  let scheduled = [];
  const emptyDoc = { querySelector: () => null };
  const mockRuntime = {
    sendMessage: (msg) => {
      messages.push(msg);
      return Promise.reject(new Error("receiving end does not exist"));
    },
  };
  const fakeSetTimeout = (fn, ms) => {
    const id = scheduled.length + 1;
    scheduled.push({ id, fn, ms });
    return id;
  };
  const results = [{ listing_id: "abc123" }, { listing_id: "def456" }];

  const firstScheduled = scheduleSelectorMissCheck(results, {
    document: emptyDoc,
    runtime: mockRuntime,
    warn: (m) => warnings.push(m),
    now: () => clock,
    setTimeout: fakeSetTimeout,
    clearTimeout: () => {},
    reset: true,
  });
  assert.equal(firstScheduled, true);
  assert.equal(scheduled.length, 1);
  assert.equal(scheduled[0].ms, 2000);

  // Fire pending check at +2000 ms
  clock += 2000;
  scheduled[0].fn();
  await Promise.resolve();

  assert.equal(warnings.length, 1);
  assert.ok(warnings[0].includes("[FloorWatch] Selector miss: 0 DOM rows matched"));
  assert.deepEqual(messages, [{ type: "CONTENT_SELECTOR_MISS", count: 2, sampleId: "abc123" }]);

  // Within 60s throttle window: must not schedule or emit again
  clock += 30000;
  const throttled = scheduleSelectorMissCheck(results, {
    document: emptyDoc,
    runtime: mockRuntime,
    warn: (m) => warnings.push(m),
    now: () => clock,
    setTimeout: fakeSetTimeout,
  });
  assert.equal(throttled, false);
  assert.equal(scheduled.length, 1);
  assert.equal(messages.length, 1);

  // After 60s throttle window: allowed again
  clock += 31000;
  const afterWindow = scheduleSelectorMissCheck(results, {
    document: emptyDoc,
    runtime: mockRuntime,
    warn: (m) => warnings.push(m),
    now: () => clock,
    setTimeout: fakeSetTimeout,
  });
  assert.equal(afterWindow, true);
  assert.equal(scheduled.length, 2);
  scheduled[1].fn();
  await Promise.resolve();
  assert.equal(warnings.length, 2);
  assert.equal(messages.length, 2);
});

test("scheduleSelectorMissCheck skips warning when DOM rows appear before timer fires and handles sync sendMessage throw", () => {
  const warnings = [];
  const messages = [];
  let rowPresent = false;
  const doc = {
    querySelector: (sel) => (rowPresent && sel.includes("late1") ? {} : null),
  };
  let cb = null;
  const ok = scheduleSelectorMissCheck([{ listing_id: "late1" }], {
    document: doc,
    runtime: {
      sendMessage: (msg) => {
        messages.push(msg);
      },
    },
    warn: (m) => warnings.push(m),
    now: () => 500000,
    setTimeout: (fn) => {
      cb = fn;
      return 1;
    },
    clearTimeout: () => {},
    reset: true,
  });
  assert.equal(ok, true);
  rowPresent = true;
  cb();
  assert.equal(warnings.length, 0);
  assert.equal(messages.length, 0);

  // Also ensure synchronous throw inside sendMessage never propagates
  rowPresent = false;
  const ok2 = scheduleSelectorMissCheck([{ listing_id: "boom1" }], {
    document: doc,
    runtime: {
      sendMessage: () => {
        throw new Error("sync failure");
      },
    },
    warn: (m) => warnings.push(m),
    now: () => 500000,
    setTimeout: (fn) => {
      fn();
      return 2;
    },
    clearTimeout: () => {},
    reset: true,
  });
  assert.equal(ok2, true);
  assert.equal(warnings.length, 1);

  // Confirm next immediate call is throttled even when setTimeout fired synchronously
  const ok3 = scheduleSelectorMissCheck([{ listing_id: "boom2" }], {
    document: doc,
    runtime: { sendMessage: () => {} },
    warn: (m) => warnings.push(m),
    now: () => 500001,
    setTimeout: () => 3,
  });
  assert.equal(ok3, false);
});

test("applyBadges safely handles missing document in Node", () => {
  assert.equal(applyBadges([]), 0);
  assert.equal(applyBadges([{ listing_id: "no-dom" }]), 0);
});
