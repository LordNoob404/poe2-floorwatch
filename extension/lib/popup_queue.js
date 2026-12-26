(function (root) {
  "use strict";

  const STYLE_ID = "fq-styles";
  function ensureStyles() {
    if (typeof document === "undefined" || !document.getElementById || document.getElementById(STYLE_ID)) return;
    const host = document.head || document.documentElement;
    if (!host || !document.createElement) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = [
      "details.fq-card summary{cursor:pointer;list-style:none;display:flex;align-items:center;justify-content:space-between;font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:#94a3b8}",
      "details.fq-card summary::-webkit-details-marker{display:none}",
      "details.fq-card[open] summary{margin-bottom:8px}",
      ".fq-summary-meta{font-size:10px;font-weight:700;color:#cbd5e1;text-transform:none;letter-spacing:0}",
      ".fq-summary-meta.paused{color:#fca5a5}.fq-summary-meta.running{color:#fcd34d}",
      ".fq-actions{display:flex;gap:5px;margin-bottom:6px}",
      ".fq-actions button{flex:1;padding:5px 6px;font-size:10.5px;background:#334155;border-color:#475569;color:#e2e8f0}",
      ".fq-actions button.fq-primary{background:#0284c7;border-color:#0369a1;color:#fff}",
      ".fq-list{display:flex;flex-direction:column;gap:4px;margin-bottom:6px;max-height:110px;overflow-y:auto}",
      ".fq-item{display:flex;align-items:center;justify-content:space-between;gap:6px;font-size:10.5px;background:#0f172a;border:1px solid #334155;border-radius:5px;padding:4px 6px}",
      ".fq-item-main{overflow:hidden;min-width:0;flex:1}",
      ".fq-item-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#e2e8f0;font-weight:600}",
      ".fq-item-sub{font-size:9.5px;color:#94a3b8;font-family:ui-monospace,SFMono-Regular,Consolas,monospace}",
      ".fq-item-sub.paused,.fq-item-sub.error{color:#fca5a5}.fq-item-sub.done{color:#6ee7b7}.fq-item-sub.running{color:#fcd34d}",
      ".fq-rm{padding:1px 5px;font-size:10px;background:transparent;border-color:#475569;color:#94a3b8}",
      ".fq-empty{font-size:10.5px;color:#64748b;font-style:italic;margin-bottom:6px}",
      ".fq-sweep{display:flex;align-items:center;justify-content:space-between;gap:6px;padding-top:6px;border-top:1px solid #334155;font-size:10.5px;color:#cbd5e1}",
      ".fq-sweep label{display:inline-flex;align-items:center;gap:5px;margin:0;font-size:10.5px;color:#cbd5e1;cursor:pointer}",
      ".fq-sweep select{width:auto;padding:2px 5px;font-size:10px}",
      ".fq-sweep-msg{font-size:9.5px;color:#64748b;margin-top:3px}.fq-sweep-msg.warn{color:#fca5a5}",
    ].join("\n");
    host.appendChild(style);
  }

  function createController() {
    if (typeof document === "undefined") return null;
    const ext = root.browser || root.chrome || null;
    const el = (id) => document.getElementById(id);
    const metaEl = el("fq-summary-meta"), addBtn = el("fq-add-btn"), startBtn = el("fq-start-btn"), pauseBtn = el("fq-pause-btn");
    const listEl = el("fq-list"), sweepCb = el("fq-sweep-cb"), sweepSel = el("fq-sweep-interval"), sweepMsg = el("fq-sweep-msg");
    if (!metaEl || !listEl) return null;
    ensureStyles();

    let ctx = { tabId: null, searchId: "", search: null, backendOnline: true };
    let lastQueue = { running: false, paused: false, pauseReason: null, items: [] };
    const send = (msg) => (ext?.runtime?.sendMessage ? ext.runtime.sendMessage(msg) : Promise.resolve(null));

    function syncControls() {
      const hasQueued = (lastQueue.items || []).some((it) => it.status === "queued" || it.status === "paused");
      if (addBtn) addBtn.disabled = !ctx.searchId;
      if (startBtn) startBtn.disabled = Boolean(lastQueue.running || !hasQueued);
      if (pauseBtn) pauseBtn.disabled = !lastQueue.running;
    }

    function renderQueue(q) {
      lastQueue = q || lastQueue;
      const items = Array.isArray(lastQueue.items) ? lastQueue.items : [];
      const totalF = items.reduce((a, it) => a + (it.fetched || 0), 0);
      const totalS = items.reduce((a, it) => a + (it.skipped || 0), 0);
      if (lastQueue.paused && lastQueue.pauseReason) { metaEl.textContent = `Paused: ${lastQueue.pauseReason}`; metaEl.className = "fq-summary-meta paused"; }
      else if (lastQueue.running) { metaEl.textContent = `Running · ${totalF} fetched · ${totalS} skip`; metaEl.className = "fq-summary-meta running"; }
      else if (items.length > 0) { metaEl.textContent = `${items.length} queued · ${totalF} fetched · ${totalS} skip`; metaEl.className = "fq-summary-meta"; }
      else { metaEl.textContent = "Empty"; metaEl.className = "fq-summary-meta"; }

      listEl.textContent = "";
      if (items.length === 0) {
        const empty = document.createElement("div");
        empty.className = "fq-empty"; empty.textContent = "No items queued. Open a trade search and click Queue Tab.";
        listEl.appendChild(empty);
      } else {
        for (const it of items) {
          const row = document.createElement("div"); row.className = "fq-item";
          const main = document.createElement("div"); main.className = "fq-item-main";
          const name = document.createElement("div"); name.className = "fq-item-name";
          name.textContent = it.itemName || it.searchId || it.id; name.title = name.textContent;
          const sub = document.createElement("div"); sub.className = `fq-item-sub ${it.status || "queued"}`;
          const sTxt = it.slicesTotal > 0 ? ` s${it.slicesDone}/${it.slicesTotal}` : "";
          sub.textContent = `${(it.status || "queued").toUpperCase()} · ${it.fetched || 0}/${it.itemCap || 150} · skip ${it.skipped || 0}${sTxt}`;
          if (it.lastError) sub.title = it.lastError;
          main.appendChild(name); main.appendChild(sub);
          const rm = document.createElement("button"); rm.type = "button"; rm.className = "fq-rm"; rm.textContent = "×"; rm.title = "Remove";
          rm.addEventListener("click", async () => { try { const r = await send({ type: "QUEUE_REMOVE", id: it.id }); if (r?.queue) renderQueue(r.queue); } catch (_) {} });
          row.appendChild(main); row.appendChild(rm); listEl.appendChild(row);
        }
      }
      syncControls();
    }

    function renderSweep(s) {
      if (!s) return;
      if (sweepCb) sweepCb.checked = Boolean(s.enabled);
      if (sweepSel && s.intervalMinutes && [...sweepSel.options].some((o) => o.value === String(s.intervalMinutes))) sweepSel.value = String(s.intervalMinutes);
      if (!sweepMsg) return;
      if (s.pausedReason) { sweepMsg.textContent = `Sweep paused: ${s.pausedReason}`; sweepMsg.className = "fq-sweep-msg warn"; }
      else if (s.lastStatus === "backend_offline") { sweepMsg.textContent = "Sweep waiting: backend offline"; sweepMsg.className = "fq-sweep-msg warn"; }
      else if (s.enabled) { sweepMsg.textContent = s.lastSummary ? `Every ${s.intervalMinutes}m · ${s.lastSummary}` : `Active (every ${s.intervalMinutes}m)`; sweepMsg.className = "fq-sweep-msg"; }
      else { sweepMsg.textContent = "Off by default (explicit opt-in only)"; sweepMsg.className = "fq-sweep-msg"; }
    }

    async function refresh() {
      try { const r = await send({ type: "QUEUE_GET_STATE" }); if (r?.queue) renderQueue(r.queue); if (r?.sweep) renderSweep(r.sweep); } catch (_) {}
    }

    if (addBtn) addBtn.addEventListener("click", async () => {
      if (!ctx.searchId) return; addBtn.disabled = true;
      try {
        const capEl = el("cap-input"), labelEl = el("label-input");
        const r = await send({ type: "QUEUE_ADD_CURRENT", tabId: ctx.tabId, searchId: ctx.searchId, itemName: (labelEl && labelEl.value.trim()) || ctx.search?.inferredLabel || ctx.searchId, itemCap: capEl ? Number(capEl.value) : 150 });
        if (r?.queue) renderQueue(r.queue);
      } catch (_) {}
      syncControls();
    });
    if (startBtn) startBtn.addEventListener("click", async () => { startBtn.disabled = true; try { const r = await send({ type: "QUEUE_START" }); if (r?.queue) renderQueue(r.queue); } catch (_) {} syncControls(); });
    if (pauseBtn) pauseBtn.addEventListener("click", async () => { pauseBtn.disabled = true; try { const r = await send({ type: "QUEUE_PAUSE" }); if (r?.queue) renderQueue(r.queue); } catch (_) {} syncControls(); });
    const pushSweep = async () => { try { const r = await send({ type: "SWEEP_SET_CONFIG", enabled: sweepCb ? sweepCb.checked : false, intervalMinutes: sweepSel ? Number(sweepSel.value) : 45 }); if (r?.sweep) renderSweep(r.sweep); } catch (_) {} };
    if (sweepCb) sweepCb.addEventListener("change", pushSweep);
    if (sweepSel) sweepSel.addEventListener("change", pushSweep);

    function setContext(next = {}) {
      const search = next.search || null;
      ctx = { tabId: typeof next.tabId === "number" ? next.tabId : null, searchId: search?.searchId || "", search, backendOnline: next.backendOnline !== false };
      syncControls(); refresh();
    }

    const pollTimer = setInterval(refresh, 3000);
    if (typeof window !== "undefined") window.addEventListener("unload", () => clearInterval(pollTimer));
    refresh();
    return { setContext, refresh, renderQueue, renderSweep };
  }

  const api = { createController };
  root.FloorWatchPopupQueue = createController() || api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : self);
