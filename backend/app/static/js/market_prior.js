import { apiJson, el, showToast } from "./api.js";
import { fmtExalt, fmtInt, fmtTimestamp } from "./format.js";
import { state } from "./state.js";
import { loadWatchlists } from "./watchlists.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const [SPARK_W, SPARK_H, SPARK_PAD] = [72, 20, 2];

function fmtCompactEx(val) {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  if (val >= 1e6) return (val / 1e6).toFixed(1) + "M ex";
  if (val >= 1e3) return (val / 1e3).toFixed(1) + "k ex";
  return fmtExalt(val);
}

function finitePoints(raw) {
  return Array.isArray(raw) ? raw.filter((n) => typeof n === "number" && Number.isFinite(n)) : [];
}

function trendTone(trendPct, pts) {
  if (typeof trendPct === "number" && Number.isFinite(trendPct)) {
    return trendPct > 0 ? "up" : trendPct < 0 ? "down" : "flat";
  }
  if (pts.length >= 2) {
    const d = pts[pts.length - 1] - pts[0];
    return d > 0 ? "up" : d < 0 ? "down" : "flat";
  }
  return "flat";
}

function svgEl(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, String(v)));
  return node;
}

function buildSparklineSvg(pts, tone) {
  if (pts.length < 2) return null;
  const min = Math.min(...pts);
  const max = Math.max(...pts);
  const span = max - min;
  const innerW = SPARK_W - SPARK_PAD * 2;
  const innerH = SPARK_H - SPARK_PAD * 2;
  const coords = pts.map((v, i) => [
    (SPARK_PAD + (i / (pts.length - 1)) * innerW).toFixed(1),
    (span === 0 ? SPARK_H / 2 : SPARK_PAD + (1 - (v - min) / span) * innerH).toFixed(1),
  ]);
  const svg = svgEl("svg", {
    class: `mp-sparkline mp-spark-${tone}`, viewBox: `0 0 ${SPARK_W} ${SPARK_H}`,
    width: SPARK_W, height: SPARK_H, role: "img", "aria-label": "7-day market trend sparkline",
  });
  svg.appendChild(svgEl("polyline", {
    fill: "none", "stroke-width": "1.6", "stroke-linecap": "round",
    "stroke-linejoin": "round", points: coords.map(([x, y]) => `${x},${y}`).join(" "),
  }));
  const [lx, ly] = coords[coords.length - 1];
  svg.appendChild(svgEl("circle", { cx: lx, cy: ly, r: "1.8" }));
  return svg;
}

export function buildMarketPriorStrip(prior) {
  if (!prior || typeof prior !== "object") return null;
  const strip = el("div", "mp-strip");
  const src = String(prior.source || "market").trim();
  const srcLower = src.toLowerCase();
  const srcCls = srcLower.includes("ninja") && srcLower.includes("scout")
    ? "mp-provider-both"
    : srcLower.includes("ninja") ? "mp-provider-ninja" : srcLower.includes("scout") ? "mp-provider-scout" : "badge-neutral";
  const tip = [prior.category, prior.item_key, prior.fetched_at ? `Updated ${fmtTimestamp(prior.fetched_at)}` : ""].filter(Boolean);
  if (tip.length > 0) strip.title = tip.join(" · ");

  const mainRow = el("div", "mp-main");
  mainRow.append(el("span", "meta-label", "Market Prior"), el("span", `badge mp-provider ${srcCls}`, src), el("span", "mp-value mono", fmtExalt(prior.primary_exalt)));
  const pts = finitePoints(prior.sparkline);
  const tone = trendTone(prior.trend_7d_pct, pts);
  if (typeof prior.trend_7d_pct === "number" && Number.isFinite(prior.trend_7d_pct)) {
    const tEl = el("span", `mp-trend mono mp-trend-${tone}`, `${prior.trend_7d_pct > 0 ? "+" : ""}${prior.trend_7d_pct.toFixed(1)}%`);
    tEl.title = "7-day trend";
    mainRow.appendChild(tEl);
  }
  const spark = buildSparklineSvg(pts, tone);
  if (spark) mainRow.appendChild(spark);
  strip.appendChild(mainRow);

  const metaBits = [];
  if (typeof prior.listing_count === "number" && Number.isFinite(prior.listing_count)) metaBits.push(`${fmtInt(prior.listing_count)} listed`);
  if (typeof prior.volume_exalt === "number" && Number.isFinite(prior.volume_exalt)) metaBits.push(`vol ${fmtCompactEx(prior.volume_exalt)}`);
  const disc = prior.discrepancy_pct;
  const hasDisc = typeof disc === "number" && Number.isFinite(disc) && Math.abs(disc) >= 30.0;
  if (metaBits.length > 0 || hasDisc) {
    const metaRow = el("div", "mp-meta");
    metaRow.appendChild(el("span", "mp-stats mono", metaBits.join(" · ")));
    if (hasDisc) {
      const pill = el("span", "badge badge-warn mp-discrepancy", `Discrepancy ${disc > 0 ? "+" : ""}${disc.toFixed(0)}%`);
      pill.title = "Local floor differs by >= 30% from external market prior";
      metaRow.appendChild(pill);
    }
    strip.appendChild(metaRow);
  }
  return strip;
}

export async function refreshMarketData(btn) {
  const prevLabel = btn ? btn.textContent : "Refresh Market";
  if (btn) { btn.disabled = true; btn.textContent = "Refreshing..."; }
  try {
    const league = state.fx && state.fx.league ? state.fx.league : null;
    const res = await apiJson("/api/market/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(league ? { league, force: true } : { force: true }),
    });
    const parts = [];
    if (res && typeof res.ninja_items_count === "number") parts.push(`${res.ninja_items_count} ninja`);
    if (res && typeof res.ninja_runes_count === "number") parts.push(`${res.ninja_runes_count} runes`);
    if (res && typeof res.poe2scout_priors_count === "number") parts.push(`${res.poe2scout_priors_count} scout`);
    showToast(`Market data refreshed${parts.length > 0 ? ` (${parts.join(", ")})` : ""}`, "ok");
    await loadWatchlists();
  } catch (err) {
    showToast("Market refresh failed: " + err.message, "err");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = prevLabel || "Refresh Market"; }
  }
}
