# PoE2 FloorWatch — To-Do List (Prioritized)

Ordered from highest priority (`P0`) to lowest priority (`P4`). All root-cause notes, formulas, **"Study first"** checks, cross-disciplinary pathways, and the offline modeling plan live in [STUDY_NOTES.md](STUDY_NOTES.md).

**Standing guardrails:** strictly read-only extension, localhost-only `127.0.0.1:8787`, single shared `RateLimitPacer`, no headless bots / Cloudflare bypasses, and `<= 400` lines per module.

---

## P0 — Immediate Accuracy Bugs, Contracts & Data Safety

- [x] **1. Math, Statistics & Weighting Quick Wins** ([notes](STUDY_NOTES.md#p0-math-and-weighting))
  - [x] Shrink Spearman `mod_weights` & replace `1.0` default with `0.25` prior (`features_matrix.py`)
  - [x] Make `compute_weighted_roll_percentile` drawback-aware (`percentiles.py`, `scorer.py`)
  - [x] Scale Pareto dominance tolerances inversely with `mod_weights` (`pareto.py`)
  - [x] Standardize residuals per bucket (`÷ σ`) before Spearman correlation (`features_matrix.py`)
  - [x] Wire `empty_socket_count` & `socketed_value_exalt` into regressor features (`features_matrix.py`)
  - [x] Split Empirical-Bayes shrinkage `m` (`m_q50 = 5`, `m_q20 = 8`, `m_sigma = 10`) (`hierarchy.py`)
  - [x] Adaptive time-decay half-life & dynamic DP score resolution (`features_matrix.py`, `percentiles.py`)
  - [x] Audit static modifier handling & Vaal-mutated `min == max` stats (`percentiles.py`, `extractor.py`)
- [x] **2. Fix `use_net_rune_price` Gross-vs-Net Mismatch & Persist DB Columns** ([notes](STUDY_NOTES.md#p0-net-rune-mismatch))
- [x] **3. Weighted CV Calibration & `use_gbdt=False` `cal_shift_log` Bug** ([notes](STUDY_NOTES.md#p0-weighted-calibration))
- [x] **4. Global Shared `RateLimitPacer`, Ref-Counted `activeBootstrapUrls` & Fetch Timeout** ([notes](STUDY_NOTES.md#p0-global-pacer-concurrency))
- [x] **5. Real Cross-Module Integration Tests (No Over-Mocking)** ([notes](STUDY_NOTES.md#p0-integration-tests))
- [x] **6. Automatic FX Re-Normalization & Stale-Model Refresh on Big Currency Swings** ([notes](STUDY_NOTES.md#p0-fx-auto-refresh))
- [x] **7. DB Growth, Pre-Migration Backups & Orphan `.pkl` GC** ([notes](STUDY_NOTES.md#p0-db-backups-gc))

## P1 — Core Pricing Signal, Query Awareness & Gathering

- [x] **8. Decode & Understand Actual Search Queries in Backend** ([notes](STUDY_NOTES.md#p1-decode-search-queries))
- [ ] **9. PoE2 Structural Price Cliffs (`sanctified`, `twice_corrupted`, `mutated`, Vaal `implicitMods`, Multi-Enchant)** ([notes](STUDY_NOTES.md#p1-poe2-structural-cliffs))
- [ ] **10. Paced Multi-Band Auto-Gather Queue (Extension)** ([notes](STUDY_NOTES.md#p1-auto-gather-queue))
- [ ] **11. Sold-Item Tracking Fixes & Listing Price-History Table** ([notes](STUDY_NOTES.md#p1-sold-tracking-and-price-history))
- [ ] **12. Real WebSocket-Status Detection on Background `/live` Tabs** ([notes](STUDY_NOTES.md#p1-live-websocket-health))
- [ ] **13. Confidence Score System (Per-Hit & Per-Bucket, `0–100%`)** ([notes](STUDY_NOTES.md#p1-confidence-score))
- [x] **14. Logging & Diagnostics Audit / Improvements** ([notes](STUDY_NOTES.md#p1-logging-audit))
- [ ] **14b. "Only These Stats/Properties Matter" (Focus / Dominant-Stat Mode)** ([notes](STUDY_NOTES.md#p1-focus-stat-mode))

## P2 — Player Features, UX Clarity & Model Guardrails

- [ ] **15. Closed-Loop Alert Precision Scorecard (Self-Evaluation)** ([notes](STUDY_NOTES.md#p2-alert-precision-scorecard))
- [ ] **16. Per-Listing Price Attribution ("Why Is Floor `1,980 ex`?")** ([notes](STUDY_NOTES.md#p2-per-listing-attribution))
- [x] **17. Gold-Fee Efficiency Gating (`min_exalt_per_10k_gold`)** ([notes](STUDY_NOTES.md#p2-gold-efficiency-gate))
- [ ] **18. Champion-vs-Challenger Model Promotion & Rollback** ([notes](STUDY_NOTES.md#p2-champion-challenger))
- [ ] **19. `Desired Corrupted` Feature (Over-Range Vaal Rolls)** ([notes](STUDY_NOTES.md#p2-desired-corrupted))
- [x] **20. UI Info Labels & Plain-English Explanations** ([notes](STUDY_NOTES.md#p2-ui-explanations))
- [x] **21. Currency UX & Alias Coverage — Regal Orbs & Orbs of Alchemy** ([notes](STUDY_NOTES.md#p2-currency-regal-alch))
- [ ] **22. Optional Periodic Sweep for Queued Items (`30–60 min`)** ([notes](STUDY_NOTES.md#p2-periodic-sweep))

## P3 — Scale, Multi-League & Convenience Polish

- [ ] **23. Rare-Item Sparsity & Slot-Level Composite Pooling** ([notes](STUDY_NOTES.md#p3-rare-slot-pooling))
- [x] **24. Persistent Master Mute / Settings Table & Discord Webhook Retry** ([notes](STUDY_NOTES.md#p3-persistent-settings-webhook))
- [x] **25. Multi-League Isolation in Feed & FX Refresh** ([notes](STUDY_NOTES.md#p3-multi-league))
- [x] **26. `poe.ninja` Item Picker / Watchlist Launcher (Dashboard)** ([notes](STUDY_NOTES.md#p3-item-picker))
- [x] **27. Upgrade Inline Trade-Page Badges (`extension/content.js`)** ([notes](STUDY_NOTES.md#p3-inline-badges))
- [x] **28. External Dump Import Polish (`listing_id` synthesis & schema help)** ([notes](STUDY_NOTES.md#p3-import-polish))

## P4 — E2E Browser Verification & Documentation

- [x] **29. Headless Browser E2E Smoke Check & Updated `README.md`** ([notes](STUDY_NOTES.md#p4-browser-e2e-readme))
- [x] **30. Read-Only Agentic Debug & Inspection CLI (`floorwatch.ps1`, `backend/cli.py`, `docs/AGENT_CLI.md`)**

---

## Strategic Study Pathways (See [RESEARCH_PATHWAYS.md](RESEARCH_PATHWAYS.md) & [STUDY_NOTES.md](STUDY_NOTES.md))

- **Pathway 1 — Market Microstructure, Survival & Econometrics** ([summary](STUDY_NOTES.md#pathway-1-microstructure) · [deep dive](RESEARCH_PATHWAYS.md#pathway-1--market-microstructure-survival-analysis--econometrics-price-discovery--liquidity))
- **Pathway 2 — Modern Statistical ML, Uncertainty & Causal Structure** ([summary](STUDY_NOTES.md#pathway-2-statistical-ml) · [deep dive](RESEARCH_PATHWAYS.md#pathway-2--modern-statistical-ml-calibrated-uncertainty--causal-representation-modeling--generalization))
- **Pathway 3 — Systems Engineering, Observability & Decision-Support UX** ([summary](STUDY_NOTES.md#pathway-3-systems-hci) · [deep dive](RESEARCH_PATHWAYS.md#pathway-3--systems-engineering-observability--decision-support-ux-reliability--human-in-the-loop))

## Offline Study Track (See [STUDY_NOTES.md](STUDY_NOTES.md))

### Phase 1 — Ready Now (`Liminal Coil` ~438, `Threaded Light` ~86)
- [ ] Data Hygiene & Distribution Audit ([notes](STUDY_NOTES.md#study-phase1-hygiene))
- [ ] Residual & Calibration Check ([notes](STUDY_NOTES.md#study-phase1-residuals))
- [ ] Simple Model Benchmarks vs. GBDT (Same 5-Fold Stratified Splits) ([notes](STUDY_NOTES.md#study-phase1-benchmarks))
- [ ] Feature & Weight Ablation Study ([notes](STUDY_NOTES.md#study-phase1-ablation))

### Phase 2 — After 3–7 Days of Live Captures & `/fetch/` Verifications
- [ ] Right-Censored Survival Analysis (`survival` / `flexsurv` or `lifelines`) ([notes](STUDY_NOTES.md#study-phase2-survival))
- [ ] Hierarchical Variance Components (`lme4` / `brms`) ([notes](STUDY_NOTES.md#study-phase2-variance))
- [ ] Chronological / Forward-Split Threshold Validation ([notes](STUDY_NOTES.md#study-phase2-forward-split))
- [ ] Better Integration of Public Market Data for Deal Assertions ([notes](STUDY_NOTES.md#study-phase2-public-market))
- [ ] Survey Open-Source Models & Mathematical Tools ([notes](STUDY_NOTES.md#study-phase2-oss-models))

---

## Already Working Automatically (`v1.1.0`)

- [x] Background `/live` tab passive capture via `filterResponseData` + `live_monitor.js` retry queue (zero extra GGG requests).
- [x] Passive browsing harvest into pooled `(league, item_name)` datasets via `/api/listings/passive-ingest` (auto-trains at `20` items).
- [x] Opt-in `Auto-refresh IDs (12m)` toggle per `/live` tab (hard-pauses on `429`).
- [x] User-initiated JSON / NDJSON / CSV import via `POST /api/listings/import` and the Dashboard Import modal.

## Explicitly Out of Scope (Do Not Do)

- Unauthenticated / headless Python or `curl` scraping against `pathofexile.com/api/trade2/*`.
- Bypassing Cloudflare challenges or automating clicks, whispers, or hideout teleports.
