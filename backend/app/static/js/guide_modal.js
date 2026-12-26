import { el } from "./api.js";

let guideBuilt = false;

function buildCard(title, body, extraClass) {
  const card = el("div", "guide-card" + (extraClass ? " " + extraClass : ""));
  card.appendChild(el("h3", "guide-card-title", title));
  body.forEach(function (line) {
    card.appendChild(el("p", "guide-card-text", line));
  });
  return card;
}

function populateGuideModal(backdrop) {
  const dialog = el("div", "modal-dialog modal-dialog-wide");
  const header = el("div", "modal-header");
  const title = el("h2", "modal-title", "How PoE2 FloorWatch Works");
  title.id = "guide-modal-title";
  const closeBtn = el("button", "modal-close", "×");
  closeBtn.type = "button";
  closeBtn.setAttribute("aria-label", "Close guide dialog");
  closeBtn.addEventListener("click", closeGuideModal);
  header.append(title, closeBtn);

  const body = el("div", "modal-body");
  const grid = el("div", "guide-grid");

  grid.appendChild(
    buildCard("1. How Floors Are Estimated", [
      "Similar Floor (Order Book): cheapest active listing with the same sockets/corruption and equal or better mod rolls.",
      "ML Floor (P20): statistical estimate of the bottom 20% clearing price from historical listings.",
      "Est. Floor (Conservative): picks the lower of the two so alerts only fire when both signals agree.",
    ])
  );
  grid.appendChild(
    buildCard("2. Deal Tiers (T0 – T3)", [
      "T3 (Jackpot): huge discount below floor or top-1% roll priced way below value.",
      "T2 (Great): strong discount or top-5% roll priced below floor.",
      "T1 (Notable): worthwhile discount meeting your minimum savings.",
      "T0: logged silently for price history and review (no sound alert).",
    ])
  );
  grid.appendChild(
    buildCard("3. Scores & Badges", [
      "Deal Score (0–100): objective flip/value rating combining discount, spread certainty, roll quality, and freshness.",
      "Fit Score (0–100): personal match against mods you pinned as Desired (never alters market floors).",
      "Full vs Book Only: Full uses both ML + Similar Floor; Book Only compares against active listings directly.",
    ])
  );
  grid.appendChild(
    buildCard("4. Finding Outliers & Shortcuts", [
      "Click any column header (Discount, Est. Floor, Roll Top %) to sort high/low and spot anomalies.",
      "Use Flagged / Extreme Only in the sidebar to inspect approximate or diverging estimates.",
      "Shortcuts: / focuses quick search · Pause freezes incoming live rows · Esc closes dialogs.",
    ])
  );

  body.appendChild(grid);
  body.appendChild(
    el(
      "div",
      "guide-note",
      "Tip: Watchlist cards start collapsed to keep the page readable. Expand Price Tiers & Buckets, Desired Mods, Thresholds, or Advanced Model Stats only when you need to tune them."
    )
  );

  const footer = el("div", "modal-footer");
  footer.appendChild(el("span", "picker-hint", "Strictly read-only — FloorWatch never clicks or whispers sellers."));
  const doneBtn = el("button", "btn btn-primary btn-sm", "Got it");
  doneBtn.type = "button";
  doneBtn.addEventListener("click", closeGuideModal);
  footer.appendChild(doneBtn);

  dialog.append(header, body, footer);
  backdrop.appendChild(dialog);
  backdrop.addEventListener("click", function (ev) {
    if (ev.target === backdrop) {
      closeGuideModal();
    }
  });
}

export function openGuideModal() {
  const modal = document.getElementById("guide-modal");
  if (!modal) return;
  if (!guideBuilt) {
    populateGuideModal(modal);
    guideBuilt = true;
  }
  modal.hidden = false;
}

export function closeGuideModal() {
  const modal = document.getElementById("guide-modal");
  if (modal) {
    modal.hidden = true;
  }
}

export function initGuideModal() {
  const modal = document.getElementById("guide-modal");
  if (!modal) return;
  if (!guideBuilt) {
    populateGuideModal(modal);
    guideBuilt = true;
  }
}
