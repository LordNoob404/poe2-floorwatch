import { appendLogEvent } from "./diagnostics.js";
import { loadEvents, upsertEvent } from "./feed.js";
import { maybeTriggerBrowserAlert, renderFx } from "./fx_audio.js";
import { state } from "./state.js";
import { loadWatchlists } from "./watchlists.js";

export function setConnectionState(kind, label) {
  const badge = document.getElementById("conn-badge");
  const text = document.getElementById("conn-label");
  if (!badge || !text) {
    return;
  }
  badge.className = "status-pill status-" + kind;
  text.textContent = label;
}

export function scheduleReconnect() {
  if (state.reconnectTimer !== null) {
    return;
  }
  state.reconnectAttempt += 1;
  const delayMs = Math.min(10000, 1000 * Math.pow(1.6, Math.min(state.reconnectAttempt, 5)));
  setConnectionState("connecting", "Reconnecting...");
  state.reconnectTimer = window.setTimeout(function () {
    state.reconnectTimer = null;
    connectStream();
  }, delayMs);
}

export function connectStream() {
  if (state.sse) {
    try {
      state.sse.close();
    } catch (_err) {
      // ignore close errors
    }
    state.sse = null;
  }

  setConnectionState("connecting", "Connecting");
  let source;
  try {
    source = new EventSource("/api/events/stream");
  } catch (_err) {
    scheduleReconnect();
    return;
  }
  state.sse = source;

  source.onopen = function () {
    state.reconnectAttempt = 0;
    setConnectionState("live", "Live");
  };

  source.addEventListener("live_hit", function (ev) {
    try {
      const hit = JSON.parse(ev.data);
      upsertEvent(hit);
      maybeTriggerBrowserAlert(hit);
    } catch (err) {
      console.warn("Invalid live_hit payload:", err);
    }
  });

  source.addEventListener("bootstrap_done", function () {
    loadWatchlists();
    loadEvents();
  });

  source.addEventListener("fx_updated", function (ev) {
    try {
      const snap = JSON.parse(ev.data);
      renderFx(snap);
    } catch (err) {
      console.warn("Invalid fx_updated payload:", err);
    }
  });

  source.addEventListener("log_event", function (ev) {
    try {
      const entry = JSON.parse(ev.data);
      appendLogEvent(entry);
    } catch (err) {
      console.warn("Invalid log_event payload:", err);
    }
  });

  source.onerror = function () {
    if (state.sse) {
      try {
        state.sse.close();
      } catch (_err) {
        // ignore
      }
      state.sse = null;
    }
    scheduleReconnect();
  };
}
