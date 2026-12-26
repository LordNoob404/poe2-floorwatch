export function fmtNum(value, digits) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return value.toFixed(digits === undefined ? 1 : digits);
}

export function fmtExalt(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return value.toFixed(1) + " ex";
}

export function fmtPctFraction(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return (value * 100).toFixed(1) + "%";
}

export function fmtSigma(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return value.toFixed(2) + "σ";
}

export function fmtInt(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return Math.round(value).toLocaleString();
}

export function fmtDealScore(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return Math.round(value) + "/100";
}

export function dealScoreBadgeClass(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "badge-deal-low";
  }
  if (value >= 75) {
    return "badge-deal-high";
  }
  if (value >= 50) {
    return "badge-deal-mid";
  }
  return "badge-deal-low";
}

export function fmtTopPct(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return "Top " + value.toFixed(1) + "%";
}

export function fmtSignedExalt(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return "—";
  }
  return (value > 0 ? "+" : "") + value.toFixed(1) + " ex";
}

export function fmtTimeShort(iso) {
  if (!iso) {
    return "—";
  }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return String(iso).slice(11, 19) || String(iso);
  }
  return d.toLocaleTimeString([], { hour12: false });
}

export function fmtListingAge(indexedAt, ageHoursFallback) {
  let hours = null;
  if (indexedAt) {
    const d = new Date(indexedAt);
    if (!Number.isNaN(d.getTime())) {
      hours = Math.max(0, (Date.now() - d.getTime()) / 3600000);
    }
  }
  if (hours === null && typeof ageHoursFallback === "number" && Number.isFinite(ageHoursFallback)) {
    hours = Math.max(0, ageHoursFallback);
  }
  if (hours === null) {
    return { text: "—", cls: "age-normal", hours: null };
  }
  let text;
  if (hours < 1 / 60) {
    text = "just now";
  } else if (hours < 1) {
    text = Math.round(hours * 60) + "m ago";
  } else if (hours < 48) {
    text = hours.toFixed(1) + "h ago";
  } else {
    text = (hours / 24).toFixed(1) + "d ago";
  }
  const cls = hours <= 2 ? "age-fresh" : hours > 24 ? "age-stale" : "age-normal";
  return { text: text, cls: cls, hours: hours };
}

export function fmtTimestamp(iso) {
  if (!iso) {
    return "never";
  }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return String(iso);
  }
  return d.toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}
