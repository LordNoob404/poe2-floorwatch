import { apiJson, el, showToast } from "./api.js";
import { fmtDealScore, fmtExalt, fmtPctFraction } from "./format.js";
import { state } from "./state.js";

let fxAllBound = false;

function fmtFxRate(val) {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  if (val === 0) return "0 ex";
  const abs = Math.abs(val);
  if (abs >= 1) return fmtExalt(val);
  if (abs >= 0.01) return val.toFixed(3).replace(/0+$/, "").replace(/\.$/, "") + " ex";
  if (abs >= 0.0001) return val.toFixed(4).replace(/0+$/, "").replace(/\.$/, "") + " ex";
  return val.toExponential(2) + " ex";
}

function fmtVol(vol) {
  if (typeof vol !== "number" || !Number.isFinite(vol) || vol <= 0) return "";
  if (vol >= 1000) return Math.round(vol).toLocaleString();
  return Number.isInteger(vol) ? String(vol) : vol.toFixed(1);
}

function setFxAllOpen(open) {
  const btn = document.getElementById("btn-fx-all");
  const panel = document.getElementById("fx-all-panel");
  if (!btn || !panel) return;
  panel.hidden = !open;
  btn.setAttribute("aria-expanded", open ? "true" : "false");
}

export function bindFxAllToggle() {
  if (fxAllBound) return;
  const btn = document.getElementById("btn-fx-all");
  const panel = document.getElementById("fx-all-panel");
  if (!btn || !panel) return;
  fxAllBound = true;
  btn.addEventListener("click", function (ev) {
    ev.stopPropagation();
    setFxAllOpen(panel.hidden);
  });
  panel.addEventListener("click", function (ev) {
    ev.stopPropagation();
  });
  document.addEventListener("click", function () {
    if (!panel.hidden) setFxAllOpen(false);
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && !panel.hidden) {
      setFxAllOpen(false);
      btn.focus();
    }
  });
}

function renderFxAllList(snapshot) {
  const listEl = document.getElementById("fx-all-list");
  if (!listEl) return;
  while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
  const rates = snapshot && snapshot.rates ? snapshot.rates : {};
  const volumes = snapshot && snapshot.volumes ? snapshot.volumes : {};
  const entries = Object.entries(rates)
    .filter(function (pair) { return typeof pair[1] === "number" && Number.isFinite(pair[1]); })
    .sort(function (a, b) { return b[1] !== a[1] ? b[1] - a[1] : a[0].localeCompare(b[0]); });
  if (entries.length === 0) {
    listEl.appendChild(el("span", "fx-all-sub", "No cached FX rates available."));
    return;
  }
  entries.forEach(function ([slug, rate]) {
    const row = el("div", "fx-all-row");
    row.appendChild(el("span", "fx-all-name mono", slug));
    const meta = el("span", "fx-all-meta");
    const volText = fmtVol(volumes[slug]);
    if (volText) meta.appendChild(el("span", "fx-all-vol mono", "vol " + volText));
    meta.appendChild(el("span", "fx-all-val mono", fmtFxRate(rate)));
    row.appendChild(meta);
    row.title = volText
      ? `${slug}: ${fmtFxRate(rate)} (volume ${volText})`
      : `${slug}: ${fmtFxRate(rate)}`;
    listEl.appendChild(row);
  });
}

/* FX Rates Bar */
export function renderFx(snapshot) {
  bindFxAllToggle();
  state.fx = snapshot || null;
  const leagueEl = document.getElementById("fx-league");
  const divEl = document.getElementById("fx-divine");
  const chaosEl = document.getElementById("fx-chaos");
  const exaltEl = document.getElementById("fx-exalt");
  const regalEl = document.getElementById("fx-regal");
  const alchEl = document.getElementById("fx-alch");
  const providerEl = document.getElementById("fx-provider");
  const staleEl = document.getElementById("fx-stale");

  if (!snapshot) {
    leagueEl.textContent = "—";
    divEl.textContent = "—";
    chaosEl.textContent = "—";
    exaltEl.textContent = "1.0 ex";
    if (regalEl) regalEl.textContent = "—";
    if (alchEl) alchEl.textContent = "—";
    providerEl.textContent = "no provider";
    staleEl.className = "status-pill status-stale";
    staleEl.textContent = "Unavailable";
    renderFxAllList(null);
    return;
  }

  const rates = snapshot.rates || {};
  leagueEl.textContent = snapshot.league || "—";
  divEl.textContent = rates.divine !== undefined ? fmtExalt(rates.divine) : "—";
  chaosEl.textContent = rates.chaos !== undefined ? fmtExalt(rates.chaos) : "—";
  exaltEl.textContent = rates.exalted !== undefined ? fmtExalt(rates.exalted) : "1.0 ex";
  if (regalEl) regalEl.textContent = rates.regal !== undefined ? fmtFxRate(rates.regal) : "—";
  if (alchEl) alchEl.textContent = rates.alch !== undefined ? fmtFxRate(rates.alch) : "—";
  providerEl.textContent = snapshot.provider || "unknown";

  if (snapshot.stale) {
    staleEl.className = "status-pill status-stale";
    staleEl.textContent = "Stale";
  } else {
    staleEl.className = "status-pill status-ok";
    staleEl.textContent = "Fresh";
  }
  staleEl.title = snapshot.fetched_at ? "Fetched: " + snapshot.fetched_at : "";
  renderFxAllList(snapshot);
}

export async function loadFx() {
  try {
    const league = state.fx && state.fx.league ? state.fx.league : "";
    const url = league ? "/api/fx?league=" + encodeURIComponent(league) : "/api/fx";
    const data = await apiJson(url);
    renderFx(data);
  } catch (err) {
    renderFx(null);
    showToast("Failed to load FX rates: " + err.message, "err");
  }
}

export async function refreshFx() {
  const btn = document.getElementById("btn-refresh-fx");
  btn.disabled = true;
  btn.textContent = "Refreshing...";
  try {
    const league = state.fx && state.fx.league ? state.fx.league : null;
    const data = await apiJson("/api/fx/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ league: league }),
    });
    renderFx(data);
    showToast("FX rates refreshed (" + (data.provider || "ok") + ")", "ok");
  } catch (err) {
    showToast("FX refresh failed: " + err.message, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "Refresh FX";
  }
}

/* Audio Controls */
export function renderMuteButton() {
  const btn = document.getElementById("btn-mute");
  if (!btn) {
    return;
  }
  btn.setAttribute("aria-pressed", state.muted ? "true" : "false");
  if (state.muted) {
    btn.textContent = "Muted";
    btn.classList.add("btn-muted-active");
  } else {
    btn.textContent = "Mute";
    btn.classList.remove("btn-muted-active");
  }
}

export async function loadAlertStatus() {
  try {
    const data = await apiJson("/api/alerts/status");
    state.muted = Boolean(data.muted);
    renderMuteButton();
  } catch (err) {
    showToast("Failed to load alert status: " + err.message, "err");
  }
}

export async function toggleMute() {
  const nextMuted = !state.muted;
  const btn = document.getElementById("btn-mute");
  btn.disabled = true;
  try {
    const data = await apiJson("/api/alerts/mute", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ muted: nextMuted }),
    });
    state.muted = Boolean(data.muted);
    renderMuteButton();
    showToast(state.muted ? "Alerts muted" : "Alerts unmuted", "ok");
  } catch (err) {
    showToast("Failed to update mute state: " + err.message, "err");
  } finally {
    btn.disabled = false;
  }
}

export async function testAlert(tier) {
  try {
    const data = await apiJson("/api/alerts/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tier: tier }),
    });
    showToast(`Played Tier ${tier} alert (${data.sound})`, "ok");
  } catch (err) {
    showToast(`Audio test T${tier} failed: ` + err.message, "err");
  }
}

export function playBrowserChime(tier) {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
      return;
    }
    if (!state.audioCtx) {
      state.audioCtx = new AudioCtx();
    }
    const ctx = state.audioCtx;
    if (ctx.state === "suspended" && typeof ctx.resume === "function") {
      ctx.resume().catch(function () {});
    }
    const now = ctx.currentTime;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    const freqMap = { 1: 523.25, 2: 659.25, 3: 880.0 };
    const durMap = { 1: 0.16, 2: 0.24, 3: 0.4 };
    osc.type = tier >= 3 ? "triangle" : "sine";
    osc.frequency.setValueAtTime(freqMap[tier] || 523.25, now);
    gain.gain.setValueAtTime(0.08, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + (durMap[tier] || 0.2));
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + (durMap[tier] || 0.2));
  } catch (_err) {
    // ignore Web Audio failures (e.g. autoplay policy)
  }
}

export function maybeTriggerBrowserAlert(hit) {
  if (!state.browserAlerts || !hit) {
    return;
  }
  const tier = Number(hit.tier) || 0;
  if (tier < 1 || !hit.alert_dispatched) {
    return;
  }
  playBrowserChime(tier);
  if (typeof window.Notification !== "undefined" && window.Notification.permission === "granted") {
    try {
      const parts = [];
      if (hit.listed_raw) {
        parts.push(hit.listed_raw);
      }
      if (typeof hit.discount_pct === "number" && Number.isFinite(hit.discount_pct)) {
        parts.push(fmtPctFraction(hit.discount_pct) + " off");
      }
      if (typeof hit.deal_score === "number" && Number.isFinite(hit.deal_score)) {
        parts.push("Score " + fmtDealScore(hit.deal_score));
      }
      new window.Notification(`[T${tier}] ${hit.item_name || "Deal Alert"}`, {
        body: parts.join(" • ") || "New floorwatch alert",
      });
    } catch (_err) {
      // ignore Notification errors
    }
  }
}
