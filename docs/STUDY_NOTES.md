# PoE2 FloorWatch — Study Notes & Surgical Implementation Guidance

Detailed reference notes, formulas, root-cause findings, cross-disciplinary study pathways, and **"Study first"** checks separated from [TODO.md](TODO.md) so the checklist stays scannable while every implementation stays surgical and grounded in evidence.

---

## Part 1 — Three Cross-Disciplinary Study Pathways (All Fields)

Three complementary research tracks spanning econometrics, statistical ML, and systems/UX engineering to uncover structural breakthroughs rather than incremental tweaks. For the full deep-investigation brief (math formulations, testable hypotheses, tooling, prerequisites, and promotion gates), see [RESEARCH_PATHWAYS.md](RESEARCH_PATHWAYS.md).

<a id="pathway-1-microstructure"></a>
### Pathway 1 — Market Microstructure, Survival & Econometrics (Price Discovery & Liquidity)
- **Limit order book vs. executed trades (survivorship bias):** Active listings are asks that *haven't cleared yet*; the true clearing curve sits underneath the surviving book. Study order-book imbalance, price-tier depth, and ask-dispersion dynamics.
- **Listing price-cut sequences:** Append-only price trajectories reveal reservation-price decay, anchoring, and seller impatience—distinguishing forced liquidations from stagnant wishlist pricing.
- **Interval- & right-censored hazard models:** Use Kaplan-Meier, Cox PH, and Weibull / Log-Logistic AFT models over `[last_verified_at - indexed_at, gone_verified_at - indexed_at]` to predict **$P(\text{clears within } T \text{ hours} \mid \text{price, rolls, fee})$** instead of static discount heuristics.
- **Resource-constrained optimal stopping (Gold + Exalt budgets):** PoE2 Instant Buyout imposes a dual currency constraint (Exalts + non-tradeable Gold fee). Study ranking deals by expected clearing profit per unit of scarce Gold (`expected_profit / gold_fee`) and per-hour turnover velocity.
- **Cross-bucket EV & option value (crafting / Vaal / socketing):** Compare an item's current price against the expected value of adjacent structural buckets (e.g., adding a missing socket, slotting high-value runes, or Vaal-corrupting `[0.78, 1.22]`) minus crafting cost.

<a id="pathway-2-statistical-ml"></a>
### Pathway 2 — Modern Statistical ML, Uncertainty & Causal Structure (Modeling & Representation)
- **Regime-adaptive model ladder:** Replace a single GBDT cutoff with sample-size-aware stages evaluated on identical stratified splits: `pareto_only` (`n < 20`) → `linear_quantile / GAM` (`20 <= n < 120`) → `monotonic GBDT / LightGBM / CatBoost` (`n >= 120`).
- **Distribution-free Conformalized Quantile Regression (`CQR`):** Calibrate `q20 / q50 / q80` intervals normalized by `bucket_sigma` so coverage guarantees hold even on heavy-tailed, corrupted, or skewed distributions.
- **Hierarchical partial pooling & weak external priors:** Combine `lme4` / `brms` / `PyMC` variance components (`m = σ² / τ²`) with `poe.ninja` / `poe2scout` priors so cold-start items and sparse buckets shrink cleanly toward informed baselines.
- **Dense rare representations & PoE2 structural mechanics:** Move beyond sparse per-`search_id` rare matrices by modeling slot-level composites (`total_ele_res`, `effective_life_es`, `dps`, open affixes) alongside unmodeled PoE2 cliffs (`sanctified`, `twice_corrupted`, `mutated`, Vaal `implicitMods`, canonical multi-enchant keys).
- **Per-listing marginal attribution (TreeSHAP / ablation):** Decompose every predicted floor into exact Exalt contributions per mod so players can immediately verify *why* the model priced an item at `X ex`.

<a id="pathway-3-systems-hci"></a>
### Pathway 3 — Systems Engineering, Observability & Decision-Support UX (Reliability & Human-in-the-Loop)
- **Unified concurrency & rate-limit safety:** Single shared global `RateLimitPacer` across all extension jobs (`bootstrapper`, `sold_verifier`, `search_client`, `auto_gather`), ref-counted `activeBootstrapUrls`, and hard timeouts (`AbortController`) on every outbound call.
- **Real-time liveness & query semantics:** Detect WebSocket disconnects in seconds via a read-only DOM observer on `/live` tabs (not a 45m hit-gap timer), and decode `search_query_json` in the backend so searches understand their own stat/price filters.
- **Observability & decision traceability:** Correlation/request IDs per batch, Tier-0 suppression/dedup traces, GGG `X-Rate-Limit-*-State` header snapshots on errors/`429`s, and unmocked cross-module contract tests so silent signature drifts cannot survive refactors.
- **Closed-loop self-evaluation:** Join `live_events` with verified listing outcomes (`gone_verified`, `sold_confidence`, unsold `>24h`) to surface an **Alert Precision Scorecard** proving whether model updates improve real sniping accuracy.
- **Sub-2-second decision ergonomics:** Surface actionable, calibrated signals (`Deal Score`, `Confidence %`, `Fit`, `Net-of-Rune`, gold efficiency, plain-English `?` tooltips, and exact narrowed trade links) with champion-vs-challenger rollback and pre-migration DB backups.

---

## Part 2 — Offline Modeling & Analysis Study Plan

> **Ground rules:** Always open `backend/data/floorwatch.db` **read-only** (`SQLITE_RO` or a copied file) so the live daemon is never locked. Anonymize (`account_name`, tokens) before sharing any plots, tables, or notebooks.

### Phase 1 — Ready Now (`Liminal Coil` ~438, `Threaded Light` ~86)

<a id="study-phase1-hygiene"></a>
#### Data Hygiene & Distribution Audit
- Plot `log(price_exalt)` by structural bucket (`skill | socket | corr | vaal_regime | enchant`), currency, and `indexed_at` age.
- Look for bimodal buckets (hidden price cliffs missing from the bucket key), FX quantization spikes, and whether `3.5 * MAD` trims legitimate high rolls or misses troll asks.

<a id="study-phase1-residuals"></a>
#### Residual & Calibration Check
- Build reliability curves and per-bucket residual boxplots comparing predicted `P20`/`P50` vs observed quantiles.
- Plot `listing_age_hours` vs `y - pred_p50` to measure true staleness/survivorship slope per item (validating shrinkage `m` and `48h` decay half-life).

<a id="study-phase1-benchmarks"></a>
#### Simple Model Benchmarks vs. GBDT (Same 5-Fold Stratified Splits)
- Compare CV pinball loss (`q=0.20`), MdAPE, and coverage across:
  - Hierarchical baseline (no mods)
  - Linear quantile regression (`quantreg::rq` / `statsmodels`)
  - Smooth GAM (`mgcv::gam`)
  - Current `HistGradientBoostingRegressor`
- Check whether small pools (`n < 100–120`, e.g. `Threaded Light`) benefit from an automatic `linear_quantile` tier between `pareto_only` (`n < 20`) and `gbdt`.

<a id="study-phase1-ablation"></a>
#### Feature & Weight Ablation Study
- Measure one-at-a-time Δ CV pinball loss for:
  - Raw `listed_exalt` vs `net_price_exalt` (`0.8x` rune haircut)
  - Current vs shrunk / standardized-residual Spearman weights
  - Raw `socket_count` vs `empty_socket_count` + `log1p(socketed_value_exalt)`
  - With vs without `log1p(age_hours)`

### Phase 2 — After 3–7 Days of Live Captures & `/fetch/` Verifications

<a id="study-phase2-survival"></a>
#### Right-Censored Survival Analysis (`survival` / `flexsurv` or `lifelines`)
- Treat `active` as right-censored and `gone_verified` / `removed_fast` (excluding `repriced`) as observed clearing events.
- Fit Kaplan-Meier curves by discount band and Weibull AFT / Cox PH models on `log(price / pred_p50)`, `roll_top_pct`, and `fee_gold` to estimate sell-through probability within `X` hours.

<a id="study-phase2-variance"></a>
#### Hierarchical Variance Components (`lme4` / `brms`)
- Once 3+ diverse items reach `n >= 200`, estimate within-bucket (`σ²`) vs between-bucket (`τ²`) variance to derive Empirical-Bayes shrinkage `m = σ² / τ²` from data instead of hand-tuning `5.0`.

<a id="study-phase2-forward-split"></a>
#### Chronological / Forward-Split Threshold Validation
- Validate Tier 1–3 discount gates on forward time splits (train Days 1–4, evaluate alerts Days 5–7) rather than random K-fold to avoid threshold snooping.

<a id="study-phase2-public-market"></a>
#### Better Integration of Public Market Data for Deal Assertions
- Study combining `poe.ninja` stash floors, `poe2scout` OHLC + daily volume, rune/soul-core prices, and liquidity trends as Bayesian priors, drift detectors, and cross-checks (especially cold-start pools, thin buckets, and high-discrepancy filtered searches).

<a id="study-phase2-oss-models"></a>
#### Survey Open-Source Models & Mathematical Tools
- Evaluate alternatives/complements for tabular quantile pricing and uncertainty:
  - `Conformalized Quantile Regression (CQR)` / `MAPIE`
  - `LightGBM` / `CatBoost` quantile loss
  - `quantreg` (`rq` / `rqss`)
  - `mgcv` GAMs
  - `grf` generalized random forests
  - `lifelines` / `flexsurv` survival models
  - `brms` / `PyMC` hierarchical Bayesian models

---

## Part 3 — Surgical Implementation Guidance ("Study First" Notes by Priority)

### P0 — Immediate Accuracy Bugs, Contracts & Data Safety

<a id="p0-math-and-weighting"></a>
#### 1. Math, Statistics & Weighting Quick Wins
Target files: `backend/app/ml/features_matrix.py`, `backend/app/features/percentiles.py`, `backend/app/ml/pareto.py`, `backend/app/ml/hierarchy.py`, `backend/app/ml/scorer.py`, `backend/app/features/extractor.py`.

1. **Shrink Spearman `mod_weights` & fix default `1.0` fallback** (`features_matrix.py`)
   - Current: `abs(corr) if corr is not None else 1.0`.
   - Fix: `w = (n / (n + 20)) * abs(corr) + (20 / (n + 20)) * 0.25` (default missing `corr` to `0.25`) so unmeasured or `n=5` noisy mods stop outranking core price drivers.
2. **Make `compute_weighted_roll_percentile` drawback-aware** (`percentiles.py`, `scorer.py`)
   - Pass `negative_mod_warnings` (or signed correlations) so negative-correlation drawback mods are zero-weighted (`0.0`) or polarity-inverted instead of boosted via `abs(corr)`.
3. **Weight-aware Pareto dominance tolerances** (`pareto.py`)
   - Scale strict dominance tolerance inversely with `mod_weights` (keep core drivers tight at `2%`, relax filler mods with `w < 0.25` to `6–8%` or skip below `0.15`) to avoid false `new_market_high_roll` / empty Pareto floors.
4. **Standardize residuals per bucket before Spearman correlation** (`features_matrix.py`)
   - Divide `(y - final_base_50)` by each bucket's shrunk MAD `σ` before running `spearmanr` so noisy corrupted/bricked buckets don't dominate clean buckets.
5. **Wire `empty_socket_count` & `socketed_value_exalt` into regressor features** (`features_matrix.py`)
   - Add `empty_socket_count` (`monotonic_cst = 0`) and `socketed_value_exalt` (`monotonic_cst = +1`) to `_ALL_EXTRA_KEYS` so a `543 ex` `Perfect Iron Rune` isn't encoded identically to a `4 ex` rune.
6. **Split Empirical-Bayes shrinkage `m` by target statistic** (`hierarchy.py`)
   - Replace single `_HIER_SHRINK_M = 5.0` with `m_q50 = 5.0`, `m_q20 = 8.0`, and `m_sigma = 10.0` to stabilize P20 floors and `bucket_sigma` on small buckets (`n = 3..10`).
7. **Adaptive time-decay half-life & dynamic DP score resolution** (`features_matrix.py`, `percentiles.py`)
   - Tie `decay_k` to `clip(median_age_hours, 48, 168)` instead of fixed `48h`.
   - Scale `-100.0 * w * log(...)` quantization dynamically within `_MAX_DP_PMF_LEN` so small weights (`w ≈ 0.1`) don't collapse adjacent rolls into integer ties.
8. **Audit static modifier handling (non-corrupt & Vaal-mutated `min == max` stats)** (`percentiles.py`, `extractor.py`)
   - Static mods without ranges (or `min == max`) are already parsed into `mod_values` and passed to GBDT/Pareto, but if constant across copies they yield `ptp == 0` (triggering the `1.0` default weight bug).
   - Fix `has_vaal_oob` & `top_pct` in `percentiles.py`: lines where `hi <= lo` (e.g., static `+[15..15] Spirit` or `50%` Spell Damage) are currently skipped even when a Vaal Orb rolls them above/below the base value.

<a id="p0-net-rune-mismatch"></a>
#### 2. Fix `use_net_rune_price` Gross-vs-Net Mismatch & Persist DB Columns
Target files: `backend/app/ml/quantile_model.py:72-80`, `backend/app/ml/scorer.py:224-248`, `backend/app/ml/pareto.py`, `backend/app/api/watchlists_api.py`, `backend/app/api/events_api.py`, `backend/app/api/market_api.py`.
- *Bug:* `quantile_model.py` trains on `net_price_exalt` when `use_net_rune_price=True`, but `scorer.py` still compares `effective_floor` against gross `listed_exalt` and `pareto.py` still ranks gross `price_exalt`.
- *Bug:* `listings.socketed_value_exalt` and `listings.net_price_exalt` columns exist in SQLite but are never populated during bootstrap, live-hit, passive-ingest, or retrain — causing `use_net_rune_price=True` to silently fall back to gross prices.
- *Fix:* Compute and persist both columns on ingest/retrain whenever `rune_valuer` has cached rates, and switch Pareto comparables + `discount_pct` / `abs_savings_exalt` / `snr_sigma` consistently to net prices when `use_net_rune_price=True`.

<a id="p0-weighted-calibration"></a>
#### 3. Weighted CV Calibration & `use_gbdt=False` `cal_shift_log` Bug
Target files: `backend/app/ml/quantile_model.py:215-225, 314-318`.
- *Bug:* `fold_model` trains with `sample_weights` (recency, seller dedup, realized sales), but `cv_pinball`, `cal_shift_log`, `oof_sigma`, and `cv_mdape` are unweighted — so one price-fixer with 15 stale copies skews calibration and `oof_sigma`.
- *Bug:* When `use_gbdt=False` (e.g. `Threaded Light` with `cv_skill_score < -0.05`), inference adds `cal_shift_log` to `base20` even though `cal_shift_log` was computed from the rejected `oof_pred_20` GBDT rather than `oof_base_20`.
- *Fix:* Compute weighted pinball/quantiles/MAD for CV metrics, compute `cal_shift_log` and `oof_sigma` from `oof_base_20` when `use_gbdt=False`, and evaluate per-bucket shrunk conformal shifts normalized by `bucket_sigma` (Pathway 2).

<a id="p0-global-pacer-concurrency"></a>
#### 4. Global Shared `RateLimitPacer`, Ref-Counted `activeBootstrapUrls` & Fetch Timeout
Target files: `extension/bootstrapper.js`, `extension/lib/sold_verifier.js`, `extension/lib/search_client.js:35-60`, `extension/lib/stream_tap.js:69-90`.
- *Issue:* `bootstrapper.js`, `sold_verifier.js`, and `search_client.js` each use separate pacers (`search_client.js` doesn't pace between candidate fallback requests at all). An `autoRefresh` firing during a `bootstrap` or `verifySold` run can collide and trigger a GGG `429`.
- *Issue:* `activeBootstrapUrls` is a plain `Set` (not a ref-counted `Map`), so concurrent calls to the same URL can drop the self-interception guard early; `tryPassiveIngest` in `stream_tap.js` has no `AbortController` timeout.
- *Fix:* Share one global `RateLimitPacer` instance across all active extension fetchers, convert `activeBootstrapUrls` to a ref-counted `Map<string, number>` (with `.has()`/`.add()`/`.delete()` compatibility wrapper), and add an `AbortController` timeout to `tryPassiveIngest`.

<a id="p0-integration-tests"></a>
#### 5. Real Cross-Module Integration Tests (No Over-Mocking)
Target files: `tests/e2e/`, `tests/unit/test_suggestions_api.py`.
- *Issue:* Mocked helpers hid the `pool_rows` contract mismatch between `suggestions_api.py` and `auto_watchlist.py` until live smoke testing.
- *Study first:* Audit every mocked boundary (`_invoke_auto_watchlist`, `rune_valuer`, `market_prior`, `sold_api`) and add minimal unmocked end-to-end contract tests using real `FloorScorer`, `Repository`, and `MarketService` (offline `MockTransport` only for HTTP).

<a id="p0-fx-auto-refresh"></a>
#### 6. Automatic FX Re-Normalization & Stale-Model Refresh on Big Currency Swings
Target files: `backend/app/main.py`, `backend/app/api/common.py`, `backend/app/api/watchlists_api.py`.
- *Issue:* `fx_rates` refreshes automatically, but `active_cache` and trained `.pkl` models stay stale after sharp `divine`/`chaos` swings (`> 10%`), skewing `pareto_floor_exalt` until manual `Re-Train`.
- *Study first:* Define safe drift threshold (e.g., `>= 5%` re-normalize DB & invalidate `active_cache`, `>= 10%` enqueue background retrain with cooldown/debounce so FX jitter never causes retrain thrashing) and verify behavior when offline/stale.

<a id="p0-db-backups-gc"></a>
#### 7. DB Growth, Pre-Migration Backups & Orphan `.pkl` GC
Target files: `backend/app/db/database.py`, `backend/app/db/watchlists_repo.py`, `backend/app/api/system_api.py`.
- *Issue:* `floorwatch.db` is already `15.39 MB` (`5.7 MB` `raw_json` across `1,185` listings), `model_snapshots` (`63` rows) is never pruned, deleted/rekeyed `.pkl` files linger, and migrations have no automatic backup.
- *Study first:* Design rolling SQLite `.backup()` snapshot before schema migrations (keep last 3), prune `model_snapshots` (keep latest N + champion/challenger), compress or selectively retain `raw_json` vs `features_json`, and garbage-collect unreferenced `.pkl` files on startup/delete.

---

### P1 — Core Pricing Signal, Query Awareness & Gathering

<a id="p1-decode-search-queries"></a>
#### 8. Decode & Understand Actual Search Queries in Backend
Target files: `backend/app/features/direct_url.py`, `backend/app/api/watchlists_api.py`, `extension/lib/stream_tap.js`.
- *Current state:* Backend treats `search_id`/`search_url` as opaque strings (`gzip.decompress` never runs in `backend/app/`); only `extension/lib/domains.js` decodes `H4sI...` IDs for stratified slicing.
- *Approach:* Decode gzipped `H4sI...` URLs in Python (and capture outgoing POST query JSON from the extension for short saved IDs) into a stored `search_query_json` column on `watchlists`.
- *Unlocks:* Auto-seeding `desired_prefs` / `min_value` from rare resist/stat intervals, explaining filtered-search vs global `poe.ninja` `discrepancy_pct` (e.g. `Threaded Light`), smarter auto-labels & rare search overlap detection, and filter-aware auto-watchlists.

<a id="p1-poe2-structural-cliffs"></a>
#### 9. PoE2 Structural Price Cliffs (`sanctified`, `twice_corrupted`, `mutated`, Vaal `implicitMods`, Multi-Enchant)
Target files: `backend/app/features/extractor.py`, `backend/app/ml/features_matrix.py`, `backend/app/ml/hierarchy.py`, `backend/app/ml/pareto_parse.py`.
- *Issue:* GGG `/api/trade2/data/filters` defines `sanctified`, `twice_corrupted`, `mutated` (*Cultivated Vaal Unique*), `fractured_item`, and `desecrated`. `special_mod_counts` is already extracted but **never used** in `features_matrix.py` or `hierarchy.py`.
- *Issue:* Corrupted Vaal `implicitMods` aren't in the bucket key — a GG Vaal implicit shares a bucket with a plain corrupted brick.
- *Issue:* `primary_enc = enchant_hashes[0]` ignores multi-enchant items and depends on array order.
- *Study first:* Extract boolean flags for `sanctified`/`twice_corrupted`/`mutated`, add canonical sorted tuples for enchants & corrupted implicits, and benchmark which splits have enough support (`n >= 10`) to promote into `hierarchy.py` bucket keys vs regressor flags.

<a id="p1-auto-gather-queue"></a>
#### 10. Paced Multi-Band Auto-Gather Queue (Extension)
Target files: `extension/lib/`, `extension/background.js`, `extension/popup.html`.
- User-started queue inside the Firefox extension using the authenticated browser session and the shared global `RateLimitPacer` (#4) across all queued items.
- Slice a target item across orthogonal price bands (`price.min`/`price.max` anchored around the cached `poe.ninja` / `poe2scout` prior) and structural buckets (`clean` vs `corrupted`, `0`/`1`/`2` sockets) to overcome GGG's ~50-ID per-query cap.
- Deduplicate / skip recently fetched `listing_id`s before calling `/fetch/` to avoid wasting rate-limit budget on unchanged listings.
- Enforce a configurable per-item / per-run cap and **hard-pause immediately** on any HTTP `429` or active penalty header.
- Log every slice, skip count, wait time, and pause reason to `FloorWatchLogger` / Diagnostics tab.

<a id="p1-sold-tracking-and-price-history"></a>
#### 11. Sold-Item Tracking Fixes & Listing Price-History Table
Target files: `backend/app/db/database.py`, `backend/app/db/listings_repo.py`, `backend/app/db/sold_repo.py`, `extension/lib/sold_verifier.js`.
- **Known sold-item tracking limitations to resolve:**
  1. Delisted/expired/tab-moved items also return `null` from `/fetch/{id}`, so `gone_verified` cannot guarantee a sale occurred.
  2. `/fetch/` verification is manual and capped at `40` candidates/click, leaving stale `active` rows unverified.
  3. `refresh-ids` skips listings `>= window_max_price` (50-ID truncation blind spot for mid/high-priced items).
  4. Exact `repriced` matching within `24h` misses seller relists after `> 24h` or after socketing/enchanting/divining.
  5. Fast flips between scrapes are missed (left-truncation), while `gone_at - indexed_at` overestimates TTS when verification runs late.
  6. `sold_24h` mixes `gone_verified` and window-only `removed_fast` equally.
  7. Realized-sale boosting (`1.0 + 1.5 * sold_confidence`) is a heuristic multiplier rather than survival-derived.
- **Planned sold-tracking fixes:** Add optional rotating gentle `/fetch/` verification batch, track **interval-censored TTS** `[last_verified_at - indexed_at, gone_verified_at - indexed_at]`, split `verified_gone_24h` vs `removed_fast_24h` in UI, and extend fuzzy `repriced` linking window/tolerance.
- **Price-history table (`listings` currently overwrites in place):**
  - *Issue:* `listings` overwrites `price_amount`, `price_exalt`, and `indexed_at` in place (`PRIMARY KEY (search_id, listing_id)`), losing price-cut history.
  - *Study first:* Choose minimal append-only schema (`listing_price_history (search_id, listing_id, price_amount, price_currency, price_exalt, observed_at, source)` written only when price actually changes), retention window, and how price cuts interact with `sold_confidence` and `repriced` linking.

<a id="p1-live-websocket-health"></a>
#### 12. Real WebSocket-Status Detection on Background `/live` Tabs
Target files: `extension/content.js`, `extension/lib/live_monitor.js`, `extension/lib/popup_health.js`.
- *Issue:* `live_monitor.js` only marks a tab `idle` (`15m`) or `stale` (`45m`) based on time since last hit — it cannot distinguish a quiet item from a disconnected WebSocket.
- *Study first:* Inspect PoE2's own live-search connection indicator DOM on both `pathofexile.com/trade2` and `pathofexile2.com/trade`, add a lightweight read-only `MutationObserver` in `content.js` reporting `ws_state` (`connected | reconnecting | disconnected | unknown`) so dead tabs flag within seconds instead of 45m.

<a id="p1-confidence-score"></a>
#### 13. Confidence Score System (Per-Hit & Per-Bucket, `0–100%`)
Target files: `backend/app/ml/scorer.py`, `backend/app/static/js/feed.js`, `backend/app/static/js/feed_detail.js`.
- Compute an explicit reliability/confidence score alongside `Deal Score` combining:
  - Bucket sample size `n`
  - Exact vs fallback bucket depth
  - `oof_sigma` / conformal interval width
  - Pareto-anchor agreement & comparable count (`>= 2`)
  - FX liquidity / external market-prior discrepancy
  - Listing age
- Use low confidence to visually warn or dampen alerts (e.g., `Low Conf` badge on sparse/noisy corrupted buckets).

<a id="p1-logging-audit"></a>
#### 14. Logging & Diagnostics Audit / Improvements
Target files: `backend/app/logging_bus.py`, `extension/lib/logger.js`, `backend/app/static/js/diagnostics.js`.
- Analyze what extra structured context is needed to diagnose real-world bugs fast (without leaking secrets/tokens/account names):
  - Correlation/request IDs per bootstrap / live-hit / verify-sold batch
  - HTTP status + GGG rate-limit header snapshots (`X-Rate-Limit-*-State`, `Retry-After`) on errors/`429`s
  - Parser anomalies (unmapped stat hashes, `missing_price`, dropped invalid entries)
  - Scoring decision traces (why a hit was capped to Tier 0 or skipped alert dedup)
  - Backend exception tracebacks
  - Log search / time-range filters + download bundle for debugging

<a id="p1-focus-stat-mode"></a>
#### 14b. "Only These Stats/Properties Matter" (Focus / Dominant-Stat Mode)
Target files: `backend/app/schemas.py`, `backend/app/features/preferences.py`, `backend/app/ml/pareto.py`, `backend/app/ml/quantile_model.py`, `backend/app/ml/scorer.py`, `backend/app/static/js/desired_editor.js`.
- *Use case (Threaded Light):* Some uniques are priced almost entirely by a single cliff stat — e.g., `Threaded Light` (`853a8bc8...`, `72afe5f0...`, `eb9112a2...`), where `#% increased Spell Damage per 10 Spirit` (`explicit.stat_2412053423`) separates `12` (max non-corrupt) from corrupted `13–15` by **orders of magnitude**, even when secondary mods (`Energy Shield`, `Mana Regen`, `Light Radius`) roll lower.
- *Study first:*
  - Add an opt-in per-watchlist `focus_only_targets: list[str]` (or `focus_mode: "normal" | "only_desired"`) setting alongside existing `desired_prefs`.
  - When enabled, restrict:
    1. **Pareto dominance** (`pareto.py`) to compare **only** the pinned stat(s)/properties (plus structural bucket cliffs like sockets/skill/enchant if kept), so an inferior secondary roll never blocks a `15%` copy from matching or dominating.
    2. **Roll percentile / `weighted_roll_top_pct`** (`percentiles.py`) to score exclusively over the pinned stat(s) (with `over_roll` awareness when paired with Desired Corrupted #19).
    3. **GBDT feature focus** (`quantile_model.py` / `features_matrix.py`): benchmark training a compact monotonic model on pinned stat(s) + structural cliffs only vs keeping secondary mods with low regularized weights (compare 5-fold CV pinball loss & MdAPE on *Threaded Light* before enabling by default).
  - Show a clear `Focus Mode` badge in the watchlist card & feed detail drawer so users always know secondary mods are excluded from ranking/dominance.

---

### P2 — Player Features, UX Clarity & Model Guardrails

<a id="p2-alert-precision-scorecard"></a>
#### 15. Closed-Loop Alert Precision Scorecard (Self-Evaluation)
Target files: `backend/app/db/events_repo.py`, `backend/app/api/system_api.py`, `backend/app/static/js/diagnostics.js`.
- *Idea:* Join `live_events` with `listings` (`gone_verified`, `sold_confidence >= 0.65`, unsold `>24h`) to report actual hit quality: `%` of Tier 1/2/3 alerts that vanished fast vs sat unsold, median time-to-vanish by tier, and false-positive rate per bucket.
- *Study first:* Guard against selection bias (unverified alerts shouldn't count as "unsold" until verified) and track cohort windows (e.g., last 7d / 30d) so model changes prove measurable precision gains.

<a id="p2-per-listing-attribution"></a>
#### 16. Per-Listing Price Attribution ("Why Is Floor `1,980 ex`?")
Target files: `backend/app/ml/quantile_model.py`, `backend/app/ml/scorer.py`, `backend/app/static/js/feed_detail.js`.
- *Idea:* Decompose each predicted floor into exact Exalt contributions per mod (e.g., *Bucket base `1,400 ex` · Extra Chaos 31% `+320 ex` · Cast Speed 25% `+260 ex`*).
- *Study first:* Benchmark fast `< 2 ms` leave-one-out / marginal ablation against bucket median across the item's 4–8 active mods (pure NumPy, zero new deps) vs `TreeSHAP` accuracy and latency; ensure sum reconciles cleanly with `model_floor_exalt`.

<a id="p2-gold-efficiency-gate"></a>
#### 17. Gold-Fee Efficiency Gating (`min_exalt_per_10k_gold`)
Target files: `backend/app/schemas.py`, `backend/app/ml/scorer.py`, `backend/app/static/js/watchlist_card.js`.
- *Issue:* Instant Buyout fees reach `25k–60k+` gold; `exalt_per_10k_gold` is shown in the detail drawer but neither `deal_score` nor tier gating penalizes terrible gold efficiency (`+12 ex` for `50k` gold vs `+12 ex` for `3k` gold).
- *Study first:* Add optional `min_exalt_per_10k_gold` gate in `WatchlistConfig` (default `0.0` disabled so existing watchlists don't change silently) and test a bounded gold-efficiency multiplier/factor in `deal_score`.

<a id="p2-champion-challenger"></a>
#### 18. Champion-vs-Challenger Model Promotion & Rollback
Target files: `backend/app/ml/quantile_model.py`, `backend/app/db/watchlists_repo.py`.
- *Issue:* Retraining unconditionally overwrites the active `.pkl`, even if a skewed scrape worsened 5-fold CV pinball loss.
- *Study first:* Compare challenger vs champion on a held-out or matched recent slice (careful not to reject legitimate regime shifts after a market crash!), keep last 2 `.pkl` artifacts, and expose rollback/force-promote in Watchlist health.

<a id="p2-desired-corrupted"></a>
#### 19. `Desired Corrupted` Feature (Over-Range Vaal Rolls)
Target files: `backend/app/schemas_v2.py`, `backend/app/features/preferences.py`, `backend/app/static/js/desired_editor.js`.
- Add a toggle/mode on `DesiredPref` (and per-watchlist) for items supporting Vaal scaling (`[0.78, 1.22]`) to prefer or require **stats above the base maximum** (or below base minimum for `lower` polarity).
- Alter preference weighting dynamically to reward over-limit rolls (e.g., bonus weight above `100%` base range, optional `require_over_roll` gate, and `corrupted: true` + `stat.min = base_max + 1` in generated auto-watchlist URLs).

<a id="p2-ui-explanations"></a>
#### 20. UI Info Labels & Plain-English Explanations
Target files: `backend/app/static/js/`.
- Add a compact `?` info tooltip/label next to **Top Price Drivers** explaining what it represents (Spearman rank correlation magnitude against bucket-centered log-price residuals, not causal guarantee).
- Add clear inline explanations/tooltips for **Desired Mods & Fit Gate** (Layer B personal fit vs objective `P20`/`P50` market floor), `alert_gate_mode`, `focus_training_on_desired`, `use_net_rune_price`, `Deal Score`, `SNR (σ)`, and `Pareto` vs `Model Floor`.

<a id="p2-currency-regal-alch"></a>
#### 21. Currency UX & Alias Coverage — Regal Orbs & Orbs of Alchemy
Target files: `backend/app/static/index.html`, `backend/app/static/js/fx_audio.js`, `backend/app/fx/slugs.py`, `backend/app/features/direct_url.py`, `backend/app/ml/auto_watchlist.py`.
- *Verified current state:* Backend `fx_rates` & `slugs.py` **already** ingest and normalize `alch` (~1.08 ex, liquid) and `regal` (~0.96 ex, liquid) plus `greater-regal-orb`/`perfect-regal-orb` (0 quarantined in DB).
- Add `Regal` and `Alch` to the dashboard FX bar (currently only `Divine`, `Chaos`, and `Exalt` are displayed by default), plus optional expandable view for all cached FX rates.
- Audit/add any missing aliases (e.g., `alchs`, `regals`, `orb-of-alchemy`, `greater-regal`, `perfect-regal`) in `slugs.py`, verify exact GGG trade slug mapping in `direct_url.py` / `auto_watchlist.py`, and allow picking `regal`/`alch` alongside `exalted`/`divine`/`chaos` where currency selectors appear.

<a id="p2-periodic-sweep"></a>
#### 22. Optional Periodic Sweep for Queued Items
Target files: `extension/lib/live_monitor.js`, `extension/lib/` (auto-gather queue).
- User-toggled gentle repeat sweep (e.g., every `30–60 min` while Firefox is open): fetch `newest` slice + run a paced `/fetch/` `verify-sold` batch.
- Pause cleanly when the backend is offline or on any `429`/penalty; never run silently by default.

---

### P3 — Scale, Multi-League & Convenience Polish

<a id="p3-rare-slot-pooling"></a>
#### 23. Rare-Item Sparsity & Slot-Level Composite Pooling
Target files: `backend/app/features/corruption.py`, `backend/app/ml/features_matrix.py`, `backend/app/ml/quantile_model.py`.
- *Issue:* Uniques pool cleanly by `(league, item_name)`, while rares remain trapped per `search_id` with sparse `NaN`-heavy matrices.
- *Study first:* Benchmark grouping rares by `(league, item_slot_class)` using dense composite/pseudo features (`total_ele_res`, `total_all_res`, `effective_life_es`, `dps`/`pdps`/`edps`, `open_prefixes`/`open_suffixes`, `ilvl`, `socket_count`, `corrupted`) and test whether cross-search pooling beats isolated rare models on CV pinball loss.

<a id="p3-persistent-settings-webhook"></a>
#### 24. Persistent Master Mute / Settings Table & Discord Webhook Retry
Target files: `backend/app/db/database.py`, `backend/app/alerts/dispatcher.py`.
- *Issue:* Master `muted` resets on backend restart, `DISCORD_WEBHOOK_URL` is env-only, and webhook POSTs lack `429`/retry backoff.
- *Study first:* Design a small `app_settings (key, value_json, updated_at)` table (never storing plaintext tokens in logs), keep env override precedence, and add bounded async retry obeying Discord `retry_after` without blocking `/live-hit`.

<a id="p3-multi-league"></a>
#### 25. Multi-League Isolation in Feed & FX Refresh
Target files: `backend/app/api/events_api.py`, `backend/app/db/events_repo.py`, `backend/app/fx/service.py`.
- *Issue:* `GET /api/events` lacks a `league` filter, and background FX refresh targets one league at a time.
- *Study first:* Audit all tables/queries for league scoping (`watchlists`, `listings`, `live_events`, `market_priors`, `watchlist_suggestions`), refresh all active leagues from `watchlists`, and add optional `league` selector to the dashboard feed when `> 1` league exists.

<a id="p3-item-picker"></a>
#### 26. `poe.ninja` Item Picker / Watchlist Launcher (Dashboard)
Target files: `backend/app/static/js/`, `backend/app/api/market_api.py`.
- Search box backed by the cached `poe.ninja` unique priors (`498+` items in `market_priors`).
- Generate the exact gzipped `status: securable` PoE2 trade search URL plus suggested orthogonal price bands so items can be opened or queued without manually building the initial search.

<a id="p3-inline-badges"></a>
#### 27. Upgrade Inline Trade-Page Badges (`extension/content.js`)
Target files: `extension/content.js`, `extension/lib/logger.js`.
- *Issue:* Page row pills still show only `T{tier} -X% | Top Y%` (missing `Deal Score`, `Fit Score`, `net X ex` rune value, `Confidence`, and `Listed Age`), with no alert if GGG changes row DOM selectors.
- *Study first:* Inspect live DOM rows on both `pathofexile.com/trade2` and `pathofexile2.com/trade`, design compact non-cluttering pill format + hover tooltip, and log selector miss warnings when `/fetch/` hits arrive but 0 pills match within 2s.

<a id="p3-import-polish"></a>
#### 28. External Dump Import Polish
Target files: `backend/app/api/market_api.py`, `backend/app/static/js/import_modal.js`.
- Optional deterministic `listing_id` synthesis (e.g., SHA-256 hash of key item/price fields) for `normalized`/`csv` imports when `listing_id` is omitted (currently skipped to avoid duplicates).
- Document supported JSON / NDJSON / CSV schemas inside the Import modal help note.

---

### P4 — E2E Browser Verification & Documentation

<a id="p4-browser-e2e-readme"></a>
#### 29. Headless Browser E2E Smoke Check & Updated `README.md`
Target files: `tests/e2e/`, `README.md`.
- *Issue:* 14 dashboard ES modules and `popup.html` rely on Node syntax/mocked-DOM checks only; `README.md` (`52` lines) predates V2 features.
- *Study first:* Pick lowest-friction browser verification (Playwright optional dev dep vs scripted Firefox headless check) covering zero console errors, Monitor/Suggestions/Diagnostics tab switching, SSE update rendering, and Import modal.
- Update `README.md` to cover V2 tabs, `Desired Mods`, `Verify Sold`, public market APIs, `pathofexile2.com`, and troubleshooting.
