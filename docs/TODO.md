# PoE2 FloorWatch — To-Do List

Planned follow-ups for `v1.2.0+` (keeping all guardrails intact: strictly read-only extension, localhost-only `127.0.0.1:8787`, single shared `RateLimitPacer`, no headless bots / Cloudflare bypasses, and `<= 400` lines per module).

## Automated Item Gathering (`v1.2.0`)

- [ ] **Paced Multi-Band Auto-Gather Queue (Extension)**
  - [ ] User-started queue inside the Firefox extension using the authenticated browser session and one shared global `RateLimitPacer` across all queued items.
  - [ ] Slice a target item across orthogonal price bands (`price.min`/`price.max` anchored around the cached `poe.ninja` / `poe2scout` prior) and structural buckets (`clean` vs `corrupted`, `0`/`1`/`2` sockets) to overcome GGG's ~50-ID per-query cap.
  - [ ] Deduplicate / skip recently fetched `listing_id`s before calling `/fetch/` to avoid wasting rate-limit budget on unchanged listings.
  - [ ] Enforce a configurable per-item / per-run cap and **hard-pause immediately** on any HTTP `429` or active penalty header.
  - [ ] Log every slice, skip count, wait time, and pause reason to `FloorWatchLogger` / Diagnostics tab.

- [ ] **Optional Periodic Sweep for Queued Items**
  - [ ] User-toggled gentle repeat sweep (e.g., every `30–60 min` while Firefox is open): fetch `newest` slice + run a paced `/fetch/` `verify-sold` batch.
  - [ ] Pause cleanly when the backend is offline or on any `429`/penalty; never run silently by default.

- [ ] **`poe.ninja` Item Picker / Watchlist Launcher (Dashboard)**
  - [ ] Search box backed by the cached `poe.ninja` unique priors (`498+` items in `market_priors`).
  - [ ] Generate the exact gzipped `status: securable` PoE2 trade search URL plus suggested orthogonal price bands so items can be opened or queued without manually building the initial search.

- [ ] **External Dump Import Polish**
  - [ ] Optional deterministic `listing_id` synthesis (e.g., SHA-256 hash of key item/price fields) for `normalized`/`csv` imports in `backend/app/api/market_api.py` when `listing_id` is omitted (currently skipped to avoid duplicates).
  - [ ] Document supported JSON / NDJSON / CSV schemas inside the Import modal help note.

- [ ] **Currency UX & Alias Coverage — Regal Orbs & Orbs of Alchemy**
  - [ ] Note: backend `fx_rates` & `slugs.py` **already** ingest and normalize `alch` (~1.08 ex, liquid) and `regal` (~0.96 ex, liquid) plus `greater-regal-orb`/`perfect-regal-orb` (0 quarantined in DB).
  - [ ] Add `Regal` and `Alch` to the dashboard FX bar (`backend/app/static/index.html`, `backend/app/static/js/fx_audio.js`) — currently only `Divine`, `Chaos`, and `Exalt` are displayed by default (plus optional expandable view for all cached FX rates).
  - [ ] Audit/add any missing aliases (e.g., `alchs`, `regals`, `orb-of-alchemy`, `greater-regal`, `perfect-regal`) in `backend/app/fx/slugs.py`, verify exact GGG trade slug mapping in `direct_url.py` / `auto_watchlist.py`, and allow picking `regal`/`alch` alongside `exalted`/`divine`/`chaos` where currency selectors appear.

## Math, Statistics & Weighting Quick Wins

- [ ] **Shrink Spearman `mod_weights` & fix default `1.0` fallback** (`backend/app/ml/features_matrix.py`)
  - Replace `abs(corr) if corr is not None else 1.0` with sample-size shrinkage `w = (n / (n + 20)) * abs(corr) + (20 / (n + 20)) * 0.25` (default missing `corr` to `0.25`) so unmeasured or `n=5` noisy mods stop outranking core price drivers.
- [ ] **Make `compute_weighted_roll_percentile` drawback-aware** (`backend/app/features/percentiles.py`, `backend/app/ml/scorer.py`)
  - Pass `negative_mod_warnings` (or signed correlations) so negative-correlation drawback mods are zero-weighted (`0.0`) or polarity-inverted instead of boosted via `abs(corr)`.
- [ ] **Weight-aware Pareto dominance tolerances** (`backend/app/ml/pareto.py`)
  - Scale strict dominance tolerance inversely with `mod_weights` (keep core drivers tight at `2%`, relax filler mods with `w < 0.25` to `6–8%` or skip below `0.15`) to avoid false `new_market_high_roll` / empty Pareto floors.
- [ ] **Standardize residuals per bucket before Spearman correlation** (`backend/app/ml/features_matrix.py`)
  - Divide `(y - final_base_50)` by each bucket's shrunk MAD `σ` before running `spearmanr` so noisy corrupted/bricked buckets don't dominate clean buckets.
- [ ] **Wire `empty_socket_count` & `socketed_value_exalt` into regressor features** (`backend/app/ml/features_matrix.py`)
  - Add `empty_socket_count` (`monotonic_cst = 0`) and `socketed_value_exalt` (`monotonic_cst = +1`) to `_ALL_EXTRA_KEYS` so a `543 ex` `Perfect Iron Rune` isn't encoded identically to a `4 ex` rune.
- [ ] **Split Empirical-Bayes shrinkage `m` by target statistic** (`backend/app/ml/hierarchy.py`)
  - Replace single `_HIER_SHRINK_M = 5.0` with `m_q50 = 5.0`, `m_q20 = 8.0`, and `m_sigma = 10.0` to stabilize P20 floors and `bucket_sigma` on small buckets (`n = 3..10`).
- [ ] **Adaptive time-decay half-life & dynamic DP score resolution** (`backend/app/ml/features_matrix.py`, `backend/app/features/percentiles.py`)
  - Tie `decay_k` to `clip(median_age_hours, 48, 168)` instead of fixed `48h`.
  - Scale `-100.0 * w * log(...)` quantization dynamically within `_MAX_DP_PMF_LEN` so small weights (`w ≈ 0.1`) don't collapse adjacent rolls into integer ties.
- [ ] **Audit static modifier handling (non-corrupt & Vaal-mutated `min == max` stats)** (`backend/app/features/percentiles.py`, `backend/app/features/extractor.py`)
  - Static mods without ranges (or `min == max`) are already parsed into `mod_values` and passed to GBDT/Pareto, but if constant across copies they yield `ptp == 0` (triggering the `1.0` default weight bug).
  - Fix `has_vaal_oob` & `top_pct` in `percentiles.py`: lines where `hi <= lo` (e.g., static `+[15..15] Spirit` or `50%` Spell Damage) are currently skipped even when a Vaal Orb rolls them above/below the base value.

## UX, Features & Scoring Systems (`v1.2.0+`)

- [ ] **UI Info Labels & Plain-English Explanations** (`backend/app/static/js/`)
  - Add a compact `?` info tooltip/label next to **Top Price Drivers** explaining what it represents (Spearman rank correlation magnitude against bucket-centered log-price residuals, not causal guarantee).
  - Add clear inline explanations/tooltips for **Desired Mods & Fit Gate** (Layer B personal fit vs objective `P20`/`P50` market floor), `alert_gate_mode`, `focus_training_on_desired`, `use_net_rune_price`, `Deal Score`, `SNR (σ)`, and `Pareto` vs `Model Floor`.
- [ ] **`Desired Corrupted` Feature (Over-Range Vaal Rolls)** (`backend/app/schemas_v2.py`, `backend/app/features/preferences.py`, `backend/app/static/js/desired_editor.js`)
  - Add a toggle/mode on `DesiredPref` (and per-watchlist) for items supporting Vaal scaling (`[0.78, 1.22]`) to prefer or require **stats above the base maximum** (or below base minimum for `lower` polarity).
  - Alter preference weighting dynamically to reward over-limit rolls (e.g., bonus weight above `100%` base range, optional `require_over_roll` gate, and `corrupted: true` + `stat.min = base_max + 1` in generated auto-watchlist URLs).
- [ ] **Confidence Score System (Per-Hit & Per-Bucket, `0–100%`)** (`backend/app/ml/scorer.py`, `backend/app/static/js/feed.js`, `feed_detail.js`)
  - Compute an explicit reliability/confidence score alongside `Deal Score` combining: bucket sample size `n`, exact vs fallback bucket depth, `oof_sigma` / conformal interval width, Pareto-anchor agreement & comparable count (`>= 2`), FX liquidity / external market-prior discrepancy, and listing age.
  - Use low confidence to visually warn or dampen alerts (e.g., `Low Conf` badge on sparse/noisy corrupted buckets).
- [ ] **Decode & Understand Actual Search Queries in Backend** (`backend/app/features/direct_url.py`, `backend/app/api/watchlists_api.py`, `extension/lib/stream_tap.js`)
  - Today the backend treats `search_id`/`search_url` as opaque strings (`gzip.decompress` never runs in `backend/app/`); only `extension/lib/domains.js` decodes `H4sI...` IDs for stratified slicing.
  - Decode gzipped `H4sI...` URLs in Python (and capture outgoing POST query JSON from the extension for short saved IDs) into a stored `search_query_json` column on `watchlists`.
  - Unlock: auto-seeding `desired_prefs` / `min_value` from rare resist/stat intervals, explaining filtered-search vs global `poe.ninja` `discrepancy_pct` (e.g. `Threaded Light`), smarter auto-labels & rare search overlap detection, and filter-aware auto-watchlists.
- [ ] **Logging & Diagnostics Audit / Improvements** (`backend/app/logging_bus.py`, `extension/lib/logger.js`, `backend/app/static/js/diagnostics.js`)
  - Analyze what extra structured context is needed to diagnose real-world bugs fast (without leaking secrets/tokens/account names): correlation/request IDs per bootstrap/live-hit/verify-sold batch, HTTP status + GGG rate-limit header snapshots (`X-Rate-Limit-*-State`, `Retry-After`) on errors/429s, parser anomalies (unmapped stat hashes, `missing_price`, dropped invalid entries), scoring decision traces (why a hit was capped to Tier 0 or skipped alert dedup), backend exception tracebacks, and log search/time-range filters + download bundle for debugging.
- [ ] **Sold-Item Tracking Fixes (Addressing Current Limitations)** (`backend/app/db/sold_repo.py`, `extension/lib/sold_verifier.js`)
  - Known issues to resolve:
    1. Delisted/expired/tab-moved items also return `null` from `/fetch/{id}`, so `gone_verified` cannot guarantee a sale occurred.
    2. `/fetch/` verification is manual and capped at `40` candidates/click, leaving stale `active` rows unverified.
    3. `refresh-ids` skips listings `>= window_max_price` (50-ID truncation blind spot for mid/high-priced items).
    4. Exact `repriced` matching within `24h` misses seller relists after >24h or after socketing/enchanting/divining.
    5. Fast flips between scrapes are missed (left-truncation), while `gone_at - indexed_at` overestimates TTS when verification runs late.
    6. `sold_24h` mixes `gone_verified` and window-only `removed_fast` equally.
    7. Realized-sale boosting (`1.0 + 1.5 * sold_confidence`) is a heuristic multiplier rather than survival-derived.
  - Planned fixes: add optional rotating gentle `/fetch/` verification batch, track **interval-censored TTS** `[last_verified_at - indexed_at, gone_verified_at - indexed_at]`, split `verified_gone_24h` vs `removed_fast_24h` in UI, and extend fuzzy `repriced` linking window/tolerance.

## To Study List (Offline Modeling & Analysis)

Always run against a **read-only** copy or `SQLITE_RO` connection to `backend/data/floorwatch.db`, and anonymize (`account_name`, tokens) before sharing any plots or notebooks.

### Phase 1 — Ready Now (`Liminal Coil` ~438, `Threaded Light` ~86)

- [ ] **Data Hygiene & Distribution Audit**
  - Plot `log(price_exalt)` by structural bucket (`skill | socket | corr | vaal_regime | enchant`), currency, and `indexed_at` age.
  - Look for bimodal buckets (hidden price cliffs missing from the bucket key), FX quantization spikes, and whether `3.5 * MAD` trims legitimate high rolls or misses troll asks.
- [ ] **Residual & Calibration Check**
  - Build reliability curves and per-bucket residual boxplots comparing predicted `P20`/`P50` vs observed quantiles.
  - Plot `listing_age_hours` vs `y - pred_p50` to measure true staleness/survivorship slope per item (validating shrinkage `m` and `48h` decay half-life).
- [ ] **Simple Model Benchmarks vs. GBDT (Same 5-Fold Stratified Splits)**
  - Compare CV pinball loss (`q=0.20`), MdAPE, and coverage across: hierarchical baseline (no mods), linear quantile regression (`quantreg::rq` / `statsmodels`), smooth GAM (`mgcv::gam`), and current `HistGradientBoostingRegressor`.
  - Check whether small pools (`n < 100–120`, e.g. `Threaded Light`) benefit from an automatic `linear_quantile` tier between `pareto_only` (`n < 20`) and `gbdt`.
- [ ] **Feature & Weight Ablation Study**
  - One-at-a-time Δ CV pinball loss: raw `listed_exalt` vs `net_price_exalt` (`0.8x` rune haircut), current vs shrunk/standardized-residual Spearman weights, raw `socket_count` vs `empty_socket_count` + `log1p(socketed_value_exalt)`, and with/without `log1p(age_hours)`.

### Phase 2 — After 3–7 Days of Live Captures & `/fetch/` Verifications

- [ ] **Right-Censored Survival Analysis (`survival` / `flexsurv` or `lifelines`)**
  - Treat `active` as right-censored and `gone_verified` / `removed_fast` (excluding `repriced`) as observed clearing events.
  - Fit Kaplan-Meier curves by discount band and Weibull AFT / Cox PH models on `log(price / pred_p50)`, `roll_top_pct`, and `fee_gold` to estimate sell-through probability within `X` hours.
- [ ] **Hierarchical Variance Components (`lme4` / `brms`)**
  - Once 3+ diverse items reach `n >= 200`, estimate within-bucket (`σ²`) vs between-bucket (`τ²`) variance to derive Empirical-Bayes shrinkage `m = σ² / τ²` from data instead of hand-tuning `5.0`.
- [ ] **Chronological / Forward-Split Threshold Validation**
  - Validate Tier 1–3 discount gates on forward time splits (train Days 1–4, evaluate alerts Days 5–7) rather than random K-fold to avoid threshold snooping.
- [ ] **Better Integration of Public Market Data for Deal Assertions**
  - Study combining `poe.ninja` stash floors, `poe2scout` OHLC + daily volume, rune/soul-core prices, and liquidity trends as Bayesian priors, drift detectors, and cross-checks (especially cold-start pools, thin buckets, and high-discrepancy filtered searches).
- [ ] **Survey Open-Source Models & Mathematical Tools**
  - Evaluate alternatives/complements for tabular quantile pricing and uncertainty: `Conformalized Quantile Regression (CQR)` / `MAPIE`, `LightGBM` / `CatBoost` quantile loss, `quantreg` (`rq`/`rqss`), `mgcv` GAMs, `grf` generalized random forests, `lifelines`/`flexsurv` survival models, and `brms`/`PyMC` hierarchical Bayesian models.

## Remaining Architectural & Reliability Weaknesses (Study Before Implementing)

Add each change surgically only after completing its short **Study first** check so we avoid regressions, bloated migrations, or over-engineering.

### High Impact

- [ ] **Listing Price-History Table** (`backend/app/db/database.py`, `listings_repo.py`)
  - *Issue:* `listings` overwrites `price_amount`, `price_exalt`, and `indexed_at` in place (`PRIMARY KEY (search_id, listing_id)`), losing price-cut history.
  - *Study first:* Choose minimal append-only schema (`listing_price_history (search_id, listing_id, price_amount, price_currency, price_exalt, observed_at, source)` written only when price actually changes), retention window, and how price cuts interact with `sold_confidence` and `repriced` linking.
- [ ] **Automatic FX Re-Normalization & Stale-Model Refresh on Big Currency Swings** (`backend/app/main.py`, `api/common.py`, `api/watchlists_api.py`)
  - *Issue:* `fx_rates` refreshes automatically, but `active_cache` and trained `.pkl` models stay stale after sharp `divine`/`chaos` swings (`> 10%`), skewing `pareto_floor_exalt` until manual `Re-Train`.
  - *Study first:* Define safe drift threshold (e.g., `>= 5%` re-normalize DB & invalidate `active_cache`, `>= 10%` enqueue background retrain with cooldown/debounce so FX jitter never causes retrain thrashing) and verify behavior when offline/stale.
- [ ] **Champion-vs-Challenger Model Promotion & Rollback** (`backend/app/ml/quantile_model.py`, `watchlists_repo.py`)
  - *Issue:* Retraining unconditionally overwrites the active `.pkl`, even if a skewed scrape worsened 5-fold CV pinball loss.
  - *Study first:* Compare challenger vs champion on a held-out or matched recent slice (careful not to reject legitimate regime shifts after a market crash!), keep last 2 `.pkl` artifacts, and expose rollback/force-promote in Watchlist health.
- [ ] **Rare-Item Sparsity & Slot-Level Composite Pooling** (`backend/app/features/corruption.py`, `ml/features_matrix.py`, `ml/quantile_model.py`)
  - *Issue:* Uniques pool cleanly by `(league, item_name)`, while rares remain trapped per `search_id` with sparse `NaN`-heavy matrices.
  - *Study first:* Benchmark grouping rares by `(league, item_slot_class)` using dense composite/pseudo features (`total_ele_res`, `total_all_res`, `effective_life_es`, `dps`/`pdps`/`edps`, `open_prefixes`/`open_suffixes`, `ilvl`, `socket_count`, `corrupted`) and test whether cross-search pooling beats isolated rare models on CV pinball loss.
- [ ] **Real Cross-Module Integration Tests (No Over-Mocking)** (`tests/e2e/`, `tests/unit/test_suggestions_api.py`)
  - *Issue:* Mocked helpers hid the `pool_rows` contract mismatch between `suggestions_api.py` and `auto_watchlist.py` until live smoke testing.
  - *Study first:* Audit every mocked boundary (`_invoke_auto_watchlist`, `rune_valuer`, `market_prior`, `sold_api`) and add minimal unmocked end-to-end contract tests using real `FloorScorer`, `Repository`, and `MarketService` (offline `MockTransport` only for HTTP).

### Medium Impact / Reliability

- [ ] **DB Growth, Pre-Migration Backups & Orphan `.pkl` GC** (`backend/app/db/database.py`, `watchlists_repo.py`, `system_api.py`)
  - *Issue:* `floorwatch.db` is already `15.39 MB` (`5.7 MB` `raw_json` across `1,185` listings), `model_snapshots` (`63` rows) is never pruned, deleted/rekeyed `.pkl` files linger, and migrations have no automatic backup.
  - *Study first:* Design rolling SQLite `.backup()` snapshot before schema migrations (keep last 3), prune `model_snapshots` (keep latest N + champion/challenger), compress or selectively retain `raw_json` vs `features_json`, and garbage-collect unreferenced `.pkl` files on startup/delete.
- [ ] **Persistent Master Mute / Settings Table & Discord Webhook Retry** (`backend/app/db/database.py`, `alerts/dispatcher.py`)
  - *Issue:* Master `muted` resets on backend restart, `DISCORD_WEBHOOK_URL` is env-only, and webhook POSTs lack `429`/retry backoff.
  - *Study first:* Design a small `app_settings (key, value_json, updated_at)` table (never storing plaintext tokens in logs), keep env override precedence, and add bounded async retry obeying Discord `retry_after` without blocking `/live-hit`.
- [ ] **Multi-League Isolation in Feed & FX Refresh** (`backend/app/api/events_api.py`, `db/events_repo.py`, `fx/service.py`)
  - *Issue:* `GET /api/events` lacks a `league` filter, and background FX refresh targets one league at a time.
  - *Study first:* Audit all tables/queries for league scoping (`watchlists`, `listings`, `live_events`, `market_priors`, `watchlist_suggestions`), refresh all active leagues from `watchlists`, and add optional `league` selector to the dashboard feed when `> 1` league exists.
- [ ] **Upgrade Inline Trade-Page Badges (`extension/content.js`)** (`extension/content.js`, `extension/lib/logger.js`)
  - *Issue:* Page row pills still show only `T{tier} -X% | Top Y%` (missing `Deal Score`, `Fit Score`, `net X ex` rune value, `Confidence`, and `Listed Age`), with no alert if GGG changes row DOM selectors.
  - *Study first:* Inspect live DOM rows on both `pathofexile.com/trade2` and `pathofexile2.com/trade`, design compact non-cluttering pill format + hover tooltip, and log selector miss warnings when `/fetch/` hits arrive but 0 pills match within 2s.

### Testing & Documentation

- [ ] **Headless Browser E2E Smoke Check & Updated `README.md`** (`tests/e2e/`, `README.md`)
  - *Issue:* 14 dashboard ES modules and `popup.html` rely on Node syntax/mocked-DOM checks only; `README.md` (`52` lines) predates V2 features.
  - *Study first:* Pick lowest-friction browser verification (Playwright optional dev dep vs scripted Firefox headless check) covering zero console errors, Monitor/Suggestions/Diagnostics tab switching, SSE update rendering, and Import modal; update `README.md` to cover V2 tabs, `Desired Mods`, `Verify Sold`, public market APIs, `pathofexile2.com`, and troubleshooting.

## Already Working Automatically (`v1.1.0`)

- [x] Background `/live` tab passive capture via `filterResponseData` + `live_monitor.js` retry queue (zero extra GGG requests).
- [x] Passive browsing harvest into pooled `(league, item_name)` datasets via `/api/listings/passive-ingest` (auto-trains at `20` items).
- [x] Opt-in `Auto-refresh IDs (12m)` toggle per `/live` tab (hard-pauses on `429`).
- [x] User-initiated JSON / NDJSON / CSV import via `POST /api/listings/import` and the Dashboard Import modal.

## Explicitly Out of Scope (Do Not Do)

- Unauthenticated / headless Python or `curl` scraping against `pathofexile.com/api/trade2/*`.
- Bypassing Cloudflare challenges or automating clicks, whispers, or hideout teleports.
