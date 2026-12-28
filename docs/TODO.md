# PoE2 FloorWatch — Active To-Do List (Prioritized)

Cleaned to show **only remaining / unexplored work**. **Research-first rule:** Statistical/modeling proposals are evaluated in [STUDY_NOTES.md](STUDY_NOTES.md) first (higher priority) and promoted to implementation below only when empirical CV / forward-split results justify chasing them.

**Standing guardrails:** strictly read-only extension, localhost-only `127.0.0.1:8787`, single shared `RateLimitPacer`, no headless bots / Cloudflare bypasses, and `<= 400` lines per module (`<= 450` for `schemas.py`).

---

## Study-First Gate (Higher Priority — See [STUDY_NOTES.md](STUDY_NOTES.md))

- [ ] **S1. Study A — Tight-Market Microstructure & Trimmed Commodity Pareto** ([notes](STUDY_NOTES.md#study-a-tight-markets-and-divine-denomination))
- [ ] **S2. Study B — Sparse/Randomized Mod Premiums (`Grip of Kulemak`), `NaN` Imputation Fix & Breakpoint Detection** ([notes](STUDY_NOTES.md#study-b-randomized-mod-premiums-and-breakpoints))
- [ ] **S3. Study C — Public API Volume, Currency-Pair Liquidity & 7d Trend Fusion (`poe.ninja` + `poe2scout`)** ([notes](STUDY_NOTES.md#study-c-public-market-trend-fusion))
- [ ] **S4. Study D — R `icenReg` / `cmprsk` Clearing Survival Re-Run** *(unblocks at `>= 50` `gone_verified` rows)* ([notes](STUDY_NOTES.md#study-d-survival-clearing-and-sales-calibration))
- [ ] **S5. Study E — Automated Retrain Cadence, Age-Adjusted Thin Buckets & Split-Conformal Calibration** ([notes](STUDY_NOTES.md#study-e-retraining-cadence-and-thin-bucket-refinements))

---

## P0 — Confirmed Bugs & UX Upgrades Ready for Implementation (or Gated on Study Results)

- [ ] **1. Auto Divine (`div`) vs. Exalt (`ex`) Denomination & Native Threshold Inputs** ([study](STUDY_NOTES.md#study-a-tight-markets-and-divine-denomination))
  - Keep internal storage and ML math normalized in Exalts so FX drift never corrupts training history.
  - Add per-watchlist display currency (`auto` default, plus manual `div` / `ex` override): auto-switch to **`div`** whenever median `>= 2.5 div` or `>= 50%` Divine-listed (*Kalandra's Touch*, *Rite of Passage*).
  - Render Feed, Floors, Savings, Watchlist cards, and Extension badges in `div` (with exact Exalts on hover) and accept threshold inputs (`Min Savings`, `T1–T3`) directly in the item's native unit.
- [ ] **2. Tight-Market Regime Calibration (`IQR / P50 < 12%` or Zero-Mod Commodities)** ([study](STUDY_NOTES.md#study-a-tight-markets-and-divine-denomination))
  - Anchor Pareto on tight/zero-mod pools (*Kalandra's Touch*, `IQR/P50 = 2.1%`) to a trimmed lower quantile (3rd-cheapest / P10) so a single `47 div` outlier cannot drag the floor `7 div` below market.
  - Enforce tick-aware Divine margins and an `SNR` guard when `σ` hits `_MIN_SIGMA (0.03)` so normal `1 div` fluctuations don't trigger aggressive false alerts while genuine `4–5 div` undercuts still fire cleanly.
- [ ] **3. Fix Sparse `NaN → median` Imputation & Add Empirical-Bayes Randomized Mod Premiums** ([study](STUDY_NOTES.md#study-b-randomized-mod-premiums-and-breakpoints))
  - Fix `SimpleImputer(strategy="median")` in `model_ladder.py` / `features_matrix.py` so absent mods on randomized items (*Grip of Kulemak*, rares, corrupted implicits/enchants) are never filled with median roll values.
  - Compute out-of-fold Empirical-Bayes shrunk log-price presence premiums per mod/enchant (`n_h / (n_h + k)`) and feed `sum_mod_premium_log`, `max_mod_premium_log`, and `chase_mod_count` into the model so unseen multi-mod combinations generalize cleanly even on `n = 50–150`.
  - Surface a **Chase Mod Value Ranking** table on Watchlists / Auto-Suggestions showing which randomized/corrupted mods drive price jumps.
- [ ] **4. Automated Price-Jump Breakpoint Detection** ([study](STUDY_NOTES.md#study-b-randomized-mod-premiums-and-breakpoints))
  - Detect exact discrete roll thresholds where price jumps sharply (e.g., `+X` Spell Skills, `T1 Spirit`, Vaal over-cap cliffs like `12% → 13%`) and expose breakpoint features to the model and Stat Price Curve UI.

## P1 — Public Market Trend Fusion, Retraining Cadence & Verified Sales

- [ ] **5. Public Market Trend & Sparkline Integration (`poe.ninja` / `poe2scout`)** ([study](STUDY_NOTES.md#study-c-public-market-trend-fusion))
  - Exploit `trend_7d_pct`, `sparkline_json`, and `primary_exalt` (already cached in `market_priors`) beyond cold-start:
    - Adapt time-decay half-lives on fast-moving markets (falling-knife protection when 7d trend drops sharply).
    - Display 7-day trend sparklines & momentum badges on Watchlist cards and Auto-Suggestions.
    - Incorporate external trend divergence as a confidence / drift signal without overriding roll-specific floors.
- [ ] **6. Scheduled / Drift-Triggered Auto-Retrain Policy** ([study](STUDY_NOTES.md#study-e-retraining-cadence-and-thin-bucket-refinements))
  - Add an opt-in periodic or drift-triggered background retrain (e.g., every 6–12h or when `Needs Re-Train` triggers with enough fresh listings), guarded by Champion-vs-Challenger so models stay fresh automatically instead of waiting for `>= 10%` FX swings or manual clicks.
- [ ] **7. Install Signed Extension `v1.2.0` & Accumulate Ground-Truth `gone_verified` Sales** ([study](STUDY_NOTES.md#study-d-survival-clearing-and-sales-calibration))
  - Install approved `v1.2.0` from Mozilla AMO and enable opt-in **Periodic Sweep** so `Verify Sold` builds `>= 50` `gone_verified` + `repriced` records across all pools (*Threaded Light*, *Rite of Passage*, *Kalandra's Touch*, *Liminal Coil*, *Grip of Kulemak*).
- [ ] **8. Optional 1-Click Alert Outcome Tag (`Bought` / `Already Sold`)**
  - Add lightweight feedback buttons on alerted Feed rows to collect exact 100% ground-truth labels for calibrating `sold_confidence`.

## P2 — Offline Study Follow-Ups (Pending Data / Validation)

- [ ] **9. Age-Adjusted Thin-Bucket Baselines** ([study](STUDY_NOTES.md#study-e-retraining-cadence-and-thin-bucket-refinements))
  - Benchmark promoting Phase 3 R Study 2's age-adjusted thin-bucket baseline (`-18.2%` pinball on `Threaded Light` `n <= 10` buckets) in pure Python.
- [ ] **10. Re-Run R Survival & Competing-Risks Study (`03_survival_and_clearing.R`) & Evaluate Live "6h Sell Probability" Badge** ([study](STUDY_NOTES.md#study-d-survival-clearing-and-sales-calibration))
  - *Blocked on Item #7 (`>= 50` `gone_verified` + `repriced` rows).* Re-run `icenReg` + `cmprsk` in R once real verified sales exist before promoting any live sell-probability badge.

---

## Completed Archive (Reference Only)

All prior roadmap items (`v1.0.0` → `v1.2.0`, legacy `P0–P4 #1–#32`, Phase 1–2 Python studies, Phase 3 R Lab setup, Regime-Adaptive Quantile Model Ladder, Pool-Aware Sold Verification `#1 vs #3`, Per-Stat `◎ Only` Focus, Live `Cut -X%` Feed Badges, and `99.8%` Live Public Rune Pricing) are completed and shipped. See git history and [STUDY_REPORT_PHASE1.md](STUDY_REPORT_PHASE1.md), [STUDY_REPORT_PHASE2.md](STUDY_REPORT_PHASE2.md), [STUDY_REPORT_PHASE2_SURVIVAL.md](STUDY_REPORT_PHASE2_SURVIVAL.md), and [STUDY_REPORT_PHASE3_R.md](STUDY_REPORT_PHASE3_R.md).

## Explicitly Out of Scope (Do Not Do)

- Unauthenticated / headless Python or `curl` scraping against `pathofexile.com/api/trade2/*`.
- Bypassing Cloudflare challenges or automating clicks, whispers, or hideout teleports.
