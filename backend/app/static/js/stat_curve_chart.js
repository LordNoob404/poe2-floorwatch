import { apiJson, el, showToast } from "./api.js";
import { fmtExalt, fmtNum } from "./format.js";
import { state, updateWatchlistState } from "./state.js";

const curveState = {
  initialized: false,
  loading: false,
  searchId: "",
  statHash: "",
  corrupted: "all",
  sockets: "",
  logScale: true,
  data: null,
};

function fmtAxisEx(v) {
  if (!Number.isFinite(v) || v <= 0) return "0";
  if (v >= 10000) return (v / 1000).toFixed(0) + "k";
  if (v >= 1000) return (v / 1000).toFixed(1) + "k";
  if (v >= 100) return Math.round(v).toString();
  if (v >= 10) return v.toFixed(0);
  return v.toFixed(1);
}

function fmtStatVal(v) {
  if (typeof v !== "number" || !Number.isFinite(v)) return "—";
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
}

function getPooledWatchlists() {
  const bestByKey = new Map();
  state.watchlists.forEach((wl) => {
    const isShared = Boolean(wl.item_group && String(wl.item_group).startsWith("unique:"));
    const key = isShared ? `${(wl.league || "").toLowerCase()}|${wl.item_group}` : wl.search_id;
    const prev = bestByKey.get(key);
    if (!prev || (wl.listing_count || 0) > (prev.listing_count || 0)) {
      bestByKey.set(key, wl);
    }
  });
  return Array.from(bestByKey.values()).sort((a, b) => (b.pool_listing_count || b.listing_count || 0) - (a.pool_listing_count || a.listing_count || 0));
}

function syncItemSelect() {
  const sel = document.getElementById("curve-item-select");
  if (!sel) return;
  const items = getPooledWatchlists();
  const prev = curveState.searchId || sel.value;
  sel.textContent = "";
  if (items.length === 0) {
    const opt = el("option", "", "No watchlists yet");
    opt.value = "";
    sel.appendChild(opt);
    curveState.searchId = "";
    return;
  }
  items.forEach((wl) => {
    const cnt = wl.pool_listing_count ?? wl.listing_count ?? 0;
    const opt = el("option", "", `${wl.item_name || wl.label} (${cnt})`);
    opt.value = wl.search_id;
    sel.appendChild(opt);
  });
  const exists = items.some((w) => w.search_id === prev);
  curveState.searchId = exists ? prev : items[0].search_id;
  sel.value = curveState.searchId;
}

function syncStatSelect(data) {
  const sel = document.getElementById("curve-stat-select");
  if (!sel) return;
  const stats = Array.isArray(data && data.available_stats) ? data.available_stats : [];
  sel.textContent = "";
  if (stats.length === 0) {
    const opt = el("option", "", "No variable stats");
    opt.value = "";
    sel.appendChild(opt);
    return;
  }
  stats.forEach((st) => {
    const wTxt = typeof st.weight === "number" && st.weight > 0 ? ` [w=${st.weight.toFixed(2)}]` : "";
    const overTxt = st.has_over_rolls ? " ★Vaal" : "";
    const opt = el("option", "", `${st.label || st.stat_hash}${wTxt}${overTxt}`);
    opt.value = st.stat_hash;
    sel.appendChild(opt);
  });
  const chosen = data && data.selected_stat ? data.selected_stat.stat_hash : stats[0].stat_hash;
  curveState.statHash = chosen || "";
  sel.value = curveState.statHash;
}

function svgEl(tag, attrs) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  Object.entries(attrs || {}).forEach(([k, v]) => {
    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  });
  return node;
}

function renderSummary(data) {
  const wrap = document.getElementById("curve-summary");
  if (!wrap) return;
  wrap.textContent = "";
  const s = (data && data.summary) || {};
  const cards = [
    ["Clean +1 Cost", s.clean_cost_per_point_exalt != null ? fmtExalt(s.clean_cost_per_point_exalt) + "/pt" : "—", "Average Floor (P20) increase per +1 stat point inside normal roll range"],
    ["Corrupted +1 Cost", s.over_roll_cost_per_point_exalt != null ? fmtExalt(s.over_roll_cost_per_point_exalt) + "/pt" : "—", "Average Floor (P20) jump per +1 stat point above normal max via Vaal corruption"],
    ["Base Max Floor", fmtExalt(s.base_max_p20_exalt), "Floor (P20) at the maximum normal uncorrupted roll"],
    ["Over-Roll Peak", s.over_roll_max_p20_exalt != null ? `${fmtExalt(s.over_roll_max_p20_exalt)}${s.over_roll_multiplier ? ` (${s.over_roll_multiplier.toFixed(1)}×)` : ""}` : "No over-rolls", "Highest Floor (P20) observed on Vaal over-rolled copies vs normal max"],
  ];
  cards.forEach(([label, val, tip]) => {
    const box = el("div", "stat-box curve-sum-card");
    box.title = tip;
    box.append(el("span", "meta-label", label), el("span", "stat-val mono", val));
    wrap.appendChild(box);
  });
}

function renderSvgChart(data) {
  const host = document.getElementById("curve-svg-wrap");
  const tipBox = document.getElementById("curve-hover-bar");
  if (!host) return;
  host.textContent = "";
  const pts = Array.isArray(data && data.points) ? data.points : [];
  if (pts.length === 0) {
    host.appendChild(el("div", "empty-state", "Not enough listings matching these filters to draw a stat price curve."));
    if (tipBox) tipBox.textContent = "Hover any point on the chart to inspect roll floor, median, and marginal +1 cost.";
    return;
  }

  const W = 760;
  const H = 250;
  const pad = { l: 58, r: 22, t: 18, b: 36 };
  const plotW = W - pad.l - pad.r;
  const plotH = H - pad.t - pad.b;

  const xs = pts.map((p) => Number(p.value));
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const spanX = maxX > minX ? maxX - minX : 1;

  const allY = [];
  pts.forEach((p) => {
    if (p.p20_exalt > 0) allY.push(p.p20_exalt);
    if (p.p50_exalt > 0) allY.push(p.p50_exalt);
    if (p.model_p20_exalt > 0) allY.push(p.model_p20_exalt);
  });
  const rawMinY = Math.max(0.5, Math.min(...allY) * 0.85);
  const rawMaxY = Math.max(rawMinY * 1.5, Math.max(...allY) * 1.15);

  const mapX = (v) => pad.l + (pts.length === 1 ? plotW / 2 : ((v - minX) / spanX) * plotW);
  const mapY = (y) => {
    const safeY = Math.max(rawMinY, Math.min(rawMaxY, y));
    if (curveState.logScale) {
      const lo = Math.log10(rawMinY);
      const hi = Math.log10(rawMaxY);
      const frac = hi > lo ? (Math.log10(safeY) - lo) / (hi - lo) : 0.5;
      return pad.t + plotH * (1 - frac);
    }
    const frac = rawMaxY > 0 ? safeY / rawMaxY : 0;
    return pad.t + plotH * (1 - frac);
  };

  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, class: "curve-svg", role: "img", "aria-label": "Stat price curve" });

  // Corrupted over-roll zone shading if base_bounds present
  const bounds = data.selected_stat && Array.isArray(data.selected_stat.base_bounds) ? data.selected_stat.base_bounds : null;
  const pol = data.selected_stat && data.selected_stat.polarity === "lower" ? "lower" : "higher";
  if (bounds && bounds.length === 2) {
    const limitVal = pol === "lower" ? Number(bounds[0]) : Number(bounds[1]);
    if (Number.isFinite(limitVal) && limitVal >= minX && limitVal < maxX && pol === "higher") {
      const bx = mapX(limitVal);
      svg.appendChild(svgEl("rect", { x: bx, y: pad.t, width: Math.max(0, pad.l + plotW - bx), height: plotH, fill: "rgba(244, 63, 94, 0.08)" }));
      svg.appendChild(svgEl("line", { x1: bx, y1: pad.t, x2: bx, y2: pad.t + plotH, stroke: "#fb7185", "stroke-dasharray": "4 4", "stroke-width": 1.2 }));
      const lbl = svgEl("text", { x: Math.min(W - pad.r - 4, bx + 6), y: pad.t + 12, fill: "#fda4af", "font-size": 10 });
      lbl.textContent = `Vaal Over-Roll (> ${fmtStatVal(limitVal)})`;
      svg.appendChild(lbl);
    }
  }

  // Horizontal gridlines & Y ticks
  const yTicks = 4;
  for (let i = 0; i <= yTicks; i++) {
    const frac = i / yTicks;
    const val = curveState.logScale
      ? Math.pow(10, Math.log10(rawMinY) + frac * (Math.log10(rawMaxY) - Math.log10(rawMinY)))
      : frac * rawMaxY;
    const py = mapY(Math.max(rawMinY, val));
    svg.appendChild(svgEl("line", { x1: pad.l, y1: py, x2: pad.l + plotW, y2: py, stroke: "rgba(148,163,184,0.14)" }));
    const tl = svgEl("text", { x: pad.l - 8, y: py + 3, "text-anchor": "end", fill: "#94a3b8", "font-size": 10 });
    tl.textContent = fmtAxisEx(val) + " ex";
    svg.appendChild(tl);
  }

  // P20-P50 shaded area
  if (pts.length >= 2) {
    const upper = pts.map((p) => `${mapX(p.value).toFixed(1)},${mapY(p.p50_exalt).toFixed(1)}`).join(" ");
    const lower = pts.slice().reverse().map((p) => `${mapX(p.value).toFixed(1)},${mapY(p.p20_exalt).toFixed(1)}`).join(" ");
    svg.appendChild(svgEl("polygon", { points: `${upper} ${lower}`, fill: "rgba(56, 189, 248, 0.14)" }));
  }

  const drawPath = (getter, stroke, dash, width) => {
    const valid = pts.filter((p) => typeof getter(p) === "number" && getter(p) > 0);
    if (valid.length < 2) return;
    const d = valid.map((p, idx) => `${idx === 0 ? "M" : "L"}${mapX(p.value).toFixed(1)},${mapY(getter(p)).toFixed(1)}`).join(" ");
    svg.appendChild(svgEl("path", { d, fill: "none", stroke, "stroke-width": width, "stroke-dasharray": dash || "" }));
  };

  drawPath((p) => p.p50_exalt, "#38bdf8", "5 4", 1.8);
  drawPath((p) => p.model_p20_exalt, "#f59e0b", "2 3", 1.5);
  drawPath((p) => p.p20_exalt, "#34d399", "", 2.4);

  // X ticks and interactive points
  const stepTick = Math.max(1, Math.ceil(pts.length / 10));
  pts.forEach((p, idx) => {
    const cx = mapX(p.value);
    const cy = mapY(p.p20_exalt);
    if (idx % stepTick === 0 || idx === pts.length - 1 || p.is_over_roll) {
      const xt = svgEl("text", { x: cx, y: H - 10, "text-anchor": "middle", fill: p.is_over_roll ? "#fda4af" : "#94a3b8", "font-size": 10 });
      xt.textContent = fmtStatVal(p.value);
      svg.appendChild(xt);
    }
    const dot = svgEl("circle", {
      cx, cy, r: p.is_over_roll ? 5.5 : 4.2,
      fill: p.is_over_roll ? "#fb7185" : "#34d399",
      stroke: "#0b0f17", "stroke-width": 1.6, class: "curve-dot",
    });
    const showPoint = () => {
      if (!tipBox) return;
      const multTxt = p.mult_vs_base_max ? ` · ${p.mult_vs_base_max.toFixed(1)}× base max` : "";
      const stepTxt = p.delta_p20_per_point != null ? ` · Δ ${p.delta_p20_per_point >= 0 ? "+" : ""}${fmtExalt(p.delta_p20_per_point)}/pt` : "";
      const tag = p.is_over_roll ? " [Vaal Over-Roll]" : (p.is_under_roll ? " [Bricked]" : "");
      tipBox.textContent = `Roll ${fmtStatVal(p.value)}${tag}: Floor ${fmtExalt(p.p20_exalt)} · Typical ${fmtExalt(p.p50_exalt)} · Min ${fmtExalt(p.min_exalt)} (n=${p.n}: ${p.clean_n} clean / ${p.corrupted_n} corr)${stepTxt}${multTxt}`;
    };
    dot.addEventListener("mouseenter", showPoint);
    dot.addEventListener("click", showPoint);
    svg.appendChild(dot);
  });

  host.appendChild(svg);
  if (tipBox) {
    const last = pts[pts.length - 1];
    tipBox.textContent = `Showing ${pts.length} roll points (${data.filtered_listings} listings). Hover any dot to inspect exact floor & +1 cost — top observed roll: ${fmtStatVal(last.value)} (${fmtExalt(last.p20_exalt)} floor, n=${last.n}).`;
  }
}

async function pinRollThreshold(searchId, statHash, minVal, btn) {
  const wl = state.watchlistById.get(searchId);
  if (!wl || !statHash) return;
  const existing = Array.isArray(wl.config && wl.config.desired_prefs) ? wl.config.desired_prefs.slice() : [];
  const idx = existing.findIndex((p) => p && p.target === statHash);
  const entry = { target: statHash, weight: 3.0, min_value: Number(minVal), polarity: "higher" };
  if (idx >= 0) existing[idx] = Object.assign({}, existing[idx], { min_value: Number(minVal) });
  else existing.push(entry);
  if (btn) btn.disabled = true;
  try {
    const updated = await apiJson(`/api/watchlists/${encodeURIComponent(searchId)}/config`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ desired_prefs: existing }),
    });
    updateWatchlistState(updated);
    showToast(`Pinned >= ${fmtStatVal(minVal)} as Desired Mod`, "ok");
  } catch (err) {
    showToast("Failed to pin desired stat: " + err.message, "err");
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderStepsTable(data) {
  const tbody = document.getElementById("curve-steps-tbody");
  if (!tbody) return;
  tbody.textContent = "";
  const steps = Array.isArray(data && data.steps) ? data.steps : [];
  if (steps.length === 0) {
    const tr = el("tr", "empty-row");
    const td = el("td", "", "Select an item & stat with multiple roll values to see marginal +1 step costs.");
    td.colSpan = 6;
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  const statHash = data.selected_stat ? data.selected_stat.stat_hash : "";
  steps.forEach((st) => {
    const tr = el("tr", st.is_corruption_step ? "curve-step-vaal" : "");
    const stepCell = el("td", "mono");
    stepCell.appendChild(el("span", "", `${fmtStatVal(st.from_val)} → ${fmtStatVal(st.to_val)}`));
    if (st.is_corruption_step) stepCell.appendChild(el("span", "badge badge-corr curve-vaal-tag", "Vaal"));
    const deltaSign = st.delta_exalt > 0 ? "+" : "";
    const multTxt = typeof st.multiplier === "number" && Number.isFinite(st.multiplier) ? `${st.multiplier.toFixed(2)}×` : "—";
    const actTd = el("td", "num");
    const pinBtn = el("button", "btn btn-secondary btn-sm", `Pin ≥ ${fmtStatVal(st.to_val)}`);
    pinBtn.type = "button";
    pinBtn.addEventListener("click", () => pinRollThreshold(data.search_id, statHash, st.to_val, pinBtn));
    actTd.appendChild(pinBtn);

    tr.append(
      stepCell,
      el("td", "num mono", `${fmtExalt(st.from_p20_exalt)} → ${fmtExalt(st.to_p20_exalt)}`),
      el("td", "num mono " + (st.cost_per_point_exalt > 0 ? "discount-neg" : "discount-pos"), `${deltaSign}${fmtExalt(st.cost_per_point_exalt)}/pt`),
      el("td", "num mono", multTxt),
      el("td", "num mono", String(st.to_n ?? 0)),
      actTd
    );
    tbody.appendChild(tr);
  });
}

export async function loadStatCurve(opts) {
  syncItemSelect();
  if (opts && opts.searchId) curveState.searchId = opts.searchId;
  if (opts && opts.statHash !== undefined) curveState.statHash = opts.statHash;
  const itemSel = document.getElementById("curve-item-select");
  if (itemSel && curveState.searchId) itemSel.value = curveState.searchId;
  if (!curveState.searchId) {
    renderSvgChart(null);
    renderStepsTable(null);
    return;
  }
  const params = new URLSearchParams();
  params.set("search_id", curveState.searchId);
  if (curveState.statHash) params.set("stat_hash", curveState.statHash);
  if (curveState.corrupted && curveState.corrupted !== "all") params.set("corrupted", curveState.corrupted);
  if (curveState.sockets !== "") params.set("sockets", curveState.sockets);
  try {
    curveState.loading = true;
    const data = await apiJson("/api/suggestions/stat-curve?" + params.toString());
    curveState.data = data;
    syncStatSelect(data);
    renderSummary(data);
    renderSvgChart(data);
    renderStepsTable(data);
  } catch (err) {
    showToast("Failed to load stat price curve: " + err.message, "err");
  } finally {
    curveState.loading = false;
  }
}

export function focusStatCurve(searchId, statHash) {
  const panel = document.getElementById("stat-curve-panel");
  if (panel && typeof panel.scrollIntoView === "function") {
    panel.scrollIntoView({ behavior: "smooth", block: "start" });
  }
  return loadStatCurve({ searchId, statHash: statHash || "" });
}

export function initStatCurve() {
  if (curveState.initialized) return loadStatCurve();
  curveState.initialized = true;
  const bind = (id, fn) => {
    const node = document.getElementById(id);
    if (node) node.addEventListener("change", fn);
  };
  bind("curve-item-select", (ev) => { curveState.searchId = ev.target.value || ""; curveState.statHash = ""; loadStatCurve(); });
  bind("curve-stat-select", (ev) => { curveState.statHash = ev.target.value || ""; loadStatCurve(); });
  bind("curve-corr-select", (ev) => { curveState.corrupted = ev.target.value || "all"; loadStatCurve(); });
  bind("curve-sock-select", (ev) => { curveState.sockets = ev.target.value; loadStatCurve(); });
  const scaleBtn = document.getElementById("btn-curve-scale");
  if (scaleBtn) {
    scaleBtn.addEventListener("click", () => {
      curveState.logScale = !curveState.logScale;
      scaleBtn.textContent = curveState.logScale ? "Scale: Log" : "Scale: Linear";
      if (curveState.data) renderSvgChart(curveState.data);
    });
  }
  return loadStatCurve();
}
