import { apiJson, showToast } from "./api.js";
import { state } from "./state.js";
import { loadSuggestions } from "./suggestions.js";
import { loadWatchlists } from "./watchlists.js";

const modalState = { initialized: false, lastFocused: null, submitting: false };
const byId = (id) => document.getElementById(id);
const FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';

function slugify(raw) {
  return String(raw || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 48);
}

function isNormalizedItem(obj) {
  return Boolean(obj && typeof obj === "object" && !Array.isArray(obj) && !obj.listing && "item_name" in obj && ("price_amount" in obj || "price_currency" in obj));
}

function parseJsonOrNdjson(text) {
  try { return JSON.parse(text); } catch (singleErr) {
    const lines = text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    if (lines.length < 2) throw singleErr;
    return lines.map((line) => {
      const parsed = JSON.parse(line);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw singleErr;
      return parsed;
    });
  }
}

function extractItems(parsed, preferred) {
  if (Array.isArray(parsed)) {
    const fmt = preferred === "auto" ? (isNormalizedItem(parsed[0]) ? "normalized" : "raw_fetch") : preferred;
    return { format: fmt, items: parsed };
  }
  if (!parsed || typeof parsed !== "object") throw new Error("JSON payload must be an object, array, or NDJSON lines.");
  if (Array.isArray(parsed.result)) return { format: preferred === "normalized" ? "normalized" : "raw_fetch", items: parsed.result };
  if (Array.isArray(parsed.normalized_items)) return { format: "normalized", items: parsed.normalized_items };
  if (Array.isArray(parsed.raw_items)) return { format: "raw_fetch", items: parsed.raw_items };
  if (Array.isArray(parsed.items)) {
    const fmt = preferred === "auto" ? (isNormalizedItem(parsed.items[0]) ? "normalized" : "raw_fetch") : preferred;
    return { format: fmt, items: parsed.items };
  }
  const fmt = preferred === "auto" ? (isNormalizedItem(parsed) ? "normalized" : "raw_fetch") : preferred;
  return { format: fmt, items: [parsed] };
}

function inferItemName(items) {
  const first = Array.isArray(items) && items.length > 0 ? items[0] : null;
  if (!first || typeof first !== "object") return "";
  if (first.item_name) return String(first.item_name);
  const inner = first.item && typeof first.item === "object" ? first.item : first;
  return String(inner.name || inner.typeLine || inner.baseType || "");
}

function setStatus(message, kind) {
  const statusEl = byId("import-status");
  if (!statusEl) return;
  statusEl.textContent = message || "";
  statusEl.className = "import-status" + (kind ? " " + kind : "");
  statusEl.hidden = !message;
}

function defaultLeague() {
  if (state.fx && state.fx.league) return state.fx.league;
  return state.watchlists.length > 0 && state.watchlists[0].league ? state.watchlists[0].league : "";
}

function onKeyDown(ev) {
  const modal = byId("import-modal");
  if (!modal || modal.hidden) return;
  if (ev.key === "Escape") { ev.preventDefault(); closeImportModal(); return; }
  if (ev.key !== "Tab") return;
  const focusable = Array.from(modal.querySelectorAll(FOCUSABLE)).filter((n) => n.getClientRects().length > 0);
  if (focusable.length === 0) return;
  const [first, last] = [focusable[0], focusable[focusable.length - 1]];
  if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
  else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
}

export function openImportModal() {
  const modal = byId("import-modal");
  if (!modal) return;
  modalState.lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const leagueInput = byId("import-league");
  if (leagueInput && !leagueInput.value.trim()) leagueInput.value = defaultLeague();
  modal.hidden = false;
  setStatus("", "");
  const ta = byId("import-text");
  if (ta) ta.focus();
}

export function closeImportModal() {
  const modal = byId("import-modal");
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  if (modalState.lastFocused && typeof modalState.lastFocused.focus === "function") modalState.lastFocused.focus();
  modalState.lastFocused = null;
}

function buildPayload() {
  const rawText = (byId("import-text").value || "").trim();
  const league = (byId("import-league").value || "").trim();
  const formatChoice = byId("import-format").value || "auto";
  const label = (byId("import-label").value || "").trim();
  const rawSearchId = (byId("import-search-id").value || "").trim();
  const retrain = Boolean(byId("import-retrain").checked);

  if (!rawText) throw new Error("Paste JSON/CSV content or select a file first.");
  if (!league) throw new Error("League is required.");

  const looksJson = rawText.startsWith("{") || rawText.startsWith("[");
  if (formatChoice === "csv" || (formatChoice === "auto" && !looksJson)) {
    return {
      search_id: slugify(rawSearchId || label) || "imported-listings",
      label: label || null,
      league,
      search_url: "",
      format: "csv",
      raw_items: [],
      normalized_items: [],
      csv_text: rawText,
      retrain,
    };
  }
  const { format, items } = extractItems(parseJsonOrNdjson(rawText), formatChoice);
  if (!Array.isArray(items) || items.length === 0) throw new Error("No listing entries found in JSON input.");
  return {
    search_id: slugify(rawSearchId || label || inferItemName(items)) || "imported-listings",
    label: label || null,
    league,
    search_url: "",
    format,
    raw_items: format === "raw_fetch" ? items : [],
    normalized_items: format === "normalized" ? items : [],
    csv_text: null,
    retrain,
  };
}

async function handleSubmit(ev) {
  ev.preventDefault();
  if (modalState.submitting) return;
  let payload;
  try { payload = buildPayload(); } catch (err) { setStatus(err.message, "err"); return; }

  const submitBtn = byId("import-submit");
  modalState.submitting = true;
  if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "Importing..."; }
  setStatus("Submitting import...", "");
  try {
    const res = await apiJson("/api/listings/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const baseMsg = `Imported ${res.imported}, skipped ${res.skipped}, quarantined ${res.quarantined}`;
    const extra = res.retrained && res.model_mode ? ` · model: ${res.model_mode}` : "";
    setStatus(`${baseMsg} (${res.search_id || payload.search_id})${extra}`, "ok");
    showToast(baseMsg, "ok");
    await Promise.allSettled([loadWatchlists(), loadSuggestions()]);
  } catch (err) {
    setStatus("Import failed: " + err.message, "err");
    showToast("Import failed: " + err.message, "err");
  } finally {
    modalState.submitting = false;
    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = "Import Listings"; }
  }
}

async function handleFileSelect(ev) {
  const file = ev.target.files && ev.target.files[0];
  const meta = byId("import-file-meta");
  if (!file) { if (meta) meta.textContent = "No file selected"; return; }
  try {
    const text = await file.text();
    const ta = byId("import-text");
    if (ta) ta.value = text;
    if (meta) meta.textContent = `${file.name} (${(file.size / 1024).toFixed(1)} KB)`;
    setStatus("", "");
  } catch (err) {
    setStatus("Could not read file: " + err.message, "err");
  }
}

export function initImportModal() {
  if (modalState.initialized) return;
  const modal = byId("import-modal");
  if (!modal) return;
  modalState.initialized = true;
  const closeBtn = byId("import-close");
  const cancelBtn = byId("import-cancel");
  const fileInput = byId("import-file");
  const form = byId("import-form");
  if (closeBtn) closeBtn.addEventListener("click", closeImportModal);
  if (cancelBtn) cancelBtn.addEventListener("click", closeImportModal);
  if (fileInput) fileInput.addEventListener("change", handleFileSelect);
  if (form) form.addEventListener("submit", handleSubmit);
  modal.addEventListener("click", (ev) => { if (ev.target === modal) closeImportModal(); });
  document.addEventListener("keydown", onKeyDown);
}
