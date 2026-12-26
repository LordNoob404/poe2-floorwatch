export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined && text !== null) {
    node.textContent = String(text);
  }
  return node;
}

export function safeHttpUrl(raw) {
  if (!raw || typeof raw !== "string") {
    return null;
  }
  try {
    const parsed = new URL(raw);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.href;
    }
    return null;
  } catch (_err) {
    return null;
  }
}

export function fallbackCopy(str, onDone) {
  try {
    const ta = document.createElement("textarea");
    ta.value = str;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    document.body.removeChild(ta);
    if (typeof onDone === "function") {
      onDone();
    }
  } catch (_err) {
    showToast("Clipboard copy failed", "err");
  }
}

export function copyText(text, label) {
  if (!text) {
    return;
  }
  const str = String(text);
  const done = function () {
    showToast("Copied " + (label || "value") + ": " + str.slice(0, 48), "ok");
  };
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    navigator.clipboard.writeText(str).then(done).catch(function () {
      fallbackCopy(str, done);
    });
  } else {
    fallbackCopy(str, done);
  }
}

export function showToast(message, kind, action) {
  const container = document.getElementById("toast-container");
  if (!container) {
    return;
  }
  const toast = el("div", "toast" + (kind ? " " + kind : ""));
  if (action && action.label && typeof action.onClick === "function") {
    const row = el("div", "toast-row");
    row.appendChild(el("span", "", message));
    const btn = el("button", "toast-action-btn", action.label);
    btn.type = "button";
    btn.addEventListener("click", function () {
      if (toast.parentNode) {
        toast.parentNode.removeChild(toast);
      }
      action.onClick();
    });
    row.appendChild(btn);
    toast.appendChild(row);
  } else {
    toast.textContent = String(message);
  }
  container.appendChild(toast);
  const delayMs = action ? 6500 : 3400;
  window.setTimeout(function () {
    if (toast.parentNode) {
      toast.parentNode.removeChild(toast);
    }
  }, delayMs);
}

export async function apiJson(url, options) {
  const resp = await fetch(url, options);
  if (!resp.ok) {
    let detail = "";
    try {
      detail = await resp.text();
    } catch (_err) {
      detail = "";
    }
    throw new Error(`HTTP ${resp.status}${detail ? ": " + detail.slice(0, 140) : ""}`);
  }
  return resp.json();
}

export function buildEventsQuery(filters) {
  const f = filters || {};
  const params = new URLSearchParams();
  if (f.itemName) {
    params.set("item_name", f.itemName);
  } else if (f.searchId) {
    params.set("search_id", f.searchId);
  }
  const league = f.league ? String(f.league).trim() : "";
  if (league) {
    params.set("league", league);
  }
  params.set("min_tier", String(f.minTier ?? 0));
  params.set("limit", String(f.limit ?? 100));
  return params.toString();
}

export async function fetchEvents(filters) {
  return apiJson("/api/events?" + buildEventsQuery(filters));
}
