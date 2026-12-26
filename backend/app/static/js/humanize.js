import { fmtExalt, fmtPctFraction, fmtTopPct } from "./format.js";

const VAAL_LABELS = {
  over: "Over-rolled",
  mixed: "Mixed rolls",
  bricked: "Bricked",
  plain: "Corrupted",
};

/**
 * Convert a technical bucket_key like `skill0|sock1|corr1|enc:none|vaal:over`
 * into a concise human-readable label and tag list.
 */
export function humanizeBucketKey(bucketKey) {
  const raw = String(bucketKey || "").trim();
  if (!raw) {
    return { label: "General", tags: [], raw: "" };
  }
  const tags = [];
  let skill = 0;
  let sock = 0;
  let corr = false;
  let enc = "none";
  let vaal = "";
  let variant = "";

  raw.split("|").forEach(function (part) {
    if (part.startsWith("skill")) {
      skill = Number(part.slice(5)) || 0;
    } else if (part.startsWith("sock")) {
      sock = Number(part.slice(4)) || 0;
    } else if (part.startsWith("corr")) {
      corr = part.slice(4) === "1" || part.slice(4) === "true";
    } else if (part.startsWith("enc:")) {
      enc = part.slice(4) || "none";
    } else if (part.startsWith("vaal:")) {
      vaal = part.slice(5) || "";
    } else if (part.startsWith("var:")) {
      variant = part.slice(4) || "";
    }
  });

  if (skill > 0) tags.push(`Lv.${skill} Skill`);
  tags.push(sock === 0 ? "0 Sockets" : sock === 1 ? "1 Socket" : `${sock} Sockets`);
  if (corr) {
    const vText = VAAL_LABELS[vaal] || "Corrupted";
    tags.push(vText === "Corrupted" ? "Corrupted" : `Corrupted (${vText})`);
  } else {
    tags.push("Clean");
  }
  if (enc && enc !== "none") {
    tags.push(enc === "other" ? "Rare Enchant" : "Enchanted");
  }
  if (variant) {
    if (variant === "other") {
      tags.push("Other Variant");
    } else {
      const shortVar = variant.replace(/^explicit\./, "").replace(/^stat_/, "");
      tags.push(shortVar.length > 16 ? `Variant ${shortVar.slice(0, 12)}` : `Var: ${shortVar}`);
    }
  }
  return { label: tags.join(" · "), tags, raw };
}

export function fmtModeLabel(mode) {
  return mode === "dual" ? "Full" : "Book Only";
}

export function fmtModeTitle(mode) {
  return mode === "dual"
    ? "Full Consensus: combines Similar Listed order-book floor with ML P20 clearing-floor model."
    : "Book Only (pareto_only): scored solely from similar active listings (no ML model active for this hit).";
}

/**
 * Plain-English model health verdict for a watchlist card.
 */
export function watchlistHealthVerdict(wl) {
  if (!wl) {
    return { label: "No Data", tone: "neutral", detail: "No watchlist data loaded yet." };
  }
  const samples = Number(wl.model_sample_count ?? wl.listing_count ?? 0) || 0;
  const mode = wl.model_mode || "pareto_only";
  const skill = typeof wl.cv_skill_score === "number" && Number.isFinite(wl.cv_skill_score)
    ? wl.cv_skill_score
    : null;
  const mdape = typeof wl.cv_mdape === "number" && Number.isFinite(wl.cv_mdape)
    ? wl.cv_mdape
    : null;

  if (wl.drift && wl.drift.drifted) {
    return {
      label: "Needs Retrain",
      tone: "warn",
      detail: wl.drift.reason || "Live pricing has shifted away from this model's recent calibration.",
    };
  }
  if (mode !== "dual" || samples < 20) {
    return {
      label: "Order-Book Only",
      tone: "neutral",
      detail: samples < 20
        ? `Only ${samples} samples collected (needs 20+ to train an ML pricing model).`
        : "Using direct similar-listing comparison without an ML model.",
    };
  }
  if (skill !== null && skill >= 0.05 && (mdape === null || mdape <= 0.45)) {
    return {
      label: "Strong Model",
      tone: "ok",
      detail: "ML pricing consistently beats simple bucket averages with solid accuracy.",
    };
  }
  if (samples < 50) {
    return {
      label: "Learning",
      tone: "info",
      detail: `Trained on ${samples} items. Gathering more listings will tighten estimates.`,
    };
  }
  return {
    label: "Fair Model",
    tone: "ok",
    detail: "ML pricing model is active and calibrated for this item pool.",
  };
}

/**
 * Return a concise 1-line human explanation for why a hit received its tier/score.
 */
export function buildHitVerdict(hit) {
  if (!hit || typeof hit !== "object") {
    return "";
  }
  if (hit.identified === false) {
    return "Unidentified item — mods are hidden in-game, so it is logged without deal alerts.";
  }
  if (hit.fx_status && hit.fx_status !== "ok") {
    return `Price currency (${hit.fx_status}) could not be reliably converted — excluded from scoring.`;
  }
  const disc = typeof hit.discount_pct === "number" && Number.isFinite(hit.discount_pct)
    ? hit.discount_pct
    : null;
  const eff = hit.effective_floor_exalt;
  const comps = Array.isArray(hit.comparable_ids) ? hit.comparable_ids.length : 0;
  const bkt = humanizeBucketKey(hit.bucket_key).label;
  const parts = [];

  if (disc === null || eff === null || eff === undefined) {
    return `Not enough comparable ${bkt.toLowerCase()} listings yet to establish a reliable floor.`;
  }
  if (disc > 0.005) {
    const compTxt = comps > 0 ? `${comps} similar ` : "";
    parts.push(
      `Listed ${fmtPctFraction(disc)} below ${compTxt}${bkt.toLowerCase()} floor (${fmtExalt(eff)})`
    );
  } else if (disc < -0.005) {
    parts.push(
      `Listed ${fmtPctFraction(Math.abs(disc))} above estimated ${bkt.toLowerCase()} floor (${fmtExalt(eff)})`
    );
  } else {
    parts.push(`Priced right at the estimated ${bkt.toLowerCase()} floor (${fmtExalt(eff)})`);
  }
  if (typeof hit.roll_top_pct === "number" && Number.isFinite(hit.roll_top_pct)) {
    parts.push(`${fmtTopPct(hit.roll_top_pct)} roll`);
  }
  if (hit.new_market_high_roll) {
    parts.push("beats all active rolls");
  }
  if (hit.pareto_soft) {
    parts.push("approximate match");
  }
  return parts.join(" · ");
}

/**
 * Identify hits with approximate, missing, or sharply diverging pricing signals
 * so users can quickly filter for anomalies/errors.
 */
export function isHitFlaggedOutlier(hit) {
  if (!hit || typeof hit !== "object") return false;
  if (hit.fx_status && hit.fx_status !== "ok") return true;
  if (hit.pareto_soft || hit.new_market_high_roll) return true;
  if (hit.identified !== false && hit.mode === "pareto_only") return true;
  const pf = hit.pareto_floor_exalt;
  const mf = hit.model_floor_exalt;
  if (
    typeof pf === "number" && pf > 0 &&
    typeof mf === "number" && mf > 0
  ) {
    const ratio = pf / mf;
    if (ratio >= 4.0 || ratio <= 0.25) return true;
  }
  return false;
}
