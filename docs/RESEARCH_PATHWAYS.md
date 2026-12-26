# PoE2 FloorWatch — Cross-Disciplinary Research Pathways

Deep-investigation guide expanding the three strategic research tracks referenced in [TODO.md](TODO.md) and [STUDY_NOTES.md](STUDY_NOTES.md). Each pathway frames a core thesis, mathematical/engineering structure, testable hypotheses against `floorwatch.db`, tooling, data prerequisites, and concrete promotion criteria.

> **Research Protocol:** Always analyze `backend/data/floorwatch.db` **read-only** (`SQLITE_RO` or a copied snapshot) so the live daemon on `127.0.0.1:8787` is never locked. Strip `account_name`, `#\d{4}` discriminators, and any tokens before exporting or sharing plots, tables, or notebooks. Validate every alert-threshold change on **chronological forward splits** (not random K-fold) to prevent snooping.

---

## Executive Overview & Pathway Comparison

| Dimension | Pathway 1: Microstructure & Survival | Pathway 2: Statistical ML & Uncertainty | Pathway 3: Systems, Observability & UX |
| --- | --- | --- | --- |
| **Core Question** | *What price actually clears, how fast, and at what Gold cost?* | *How do we predict accurate, calibrated floors on small, cliffed markets?* | *How do we guarantee zero lost data, zero `429` collisions, and `< 2s` decisions?* |
| **Primary Failure Mode Addressed** | Survivorship bias, stagnant asks, wasted Gold fees | Overfitting small pools (`n < 100`), uncalibrated `P20`, unmodeled Vaal cliffs | Silent WebSocket death, rate-limit collisions, unverified refactors, alert fatigue |
| **Key Output in Product** | Sell-through probability, `exalt / 10k gold` frontier, crafting EV | Regime-adaptive model ladder, `CQR` intervals, per-listing attribution | Global pacer, DOM `ws_state`, Alert Precision Scorecard, glanceable pills |
| **Primary Sandbox** | R (`survival`, `flexsurv`, `icenReg`) / Python (`lifelines`) | R (`quantreg`, `mgcv`, `lme4`, `brms`) / Python (`MAPIE`, `LightGBM`, `shap`) | Firefox MV3, SQLite, Playwright/headless smoke tests, structured logs |
| **Unlocks From** | `listing_price_history`, `/fetch/` `gone_verified`, interval TTS | `P0` math/net-price/weighted-CV fixes, `search_query_json`, PoE2 cliff flags | Unified `RateLimitPacer`, ref-counted guards, correlation IDs, `live_events` join |

---

## Pathway 1 — Market Microstructure, Survival Analysis & Econometrics (Price Discovery & Liquidity)

### Core Thesis
Public trade listings represent the **surviving limit order book (asks)**, not executed transactions. Underpriced items clear rapidly and disappear from snapshots (*left-truncation* and *event selection*), while overpriced wishlist asks linger for days (*right-censoring* and *survivorship bias*). Treating asking prices as fair value systematically biases floors upward and conflates illiquid trophy items with liquid flips.

### Mathematical & Conceptual Framing

1. **Survivor & Hazard Formulation of Clearing Time**
   Let $T$ be the time from listing index to removal/sale given covariates $x$ (relative discount $\log(P / \hat{P}_{50})$, `roll_top_pct`, `fee_gold`, `corrupted`, bucket liquidity). The survivor function is:
   $$S(t \mid x) = P(T > t \mid x) = \exp\!\left(-\int_0^t h(u \mid x)\,du\right)$$
   - **Active listings** at observation time $t_c$ contribute right-censored likelihood $S(t_c \mid x)$.
   - **Disappearances verified via `/fetch/`** between the last positive check $L = t_{\text{last\_verified}} - t_{\text{indexed}}$ and the first `null` check $R = t_{\text{gone\_verified}} - t_{\text{indexed}}$ contribute **interval-censored** likelihood:
     $$\mathcal{L}_i = S(L_i \mid x_i) - S(R_i \mid x_i)$$
   - **Parametric Accelerated Failure Time (AFT) models** (Weibull, Log-Logistic) model $\log T = \mu + x^\top \beta + \sigma \varepsilon$, directly yielding **sell-through probability** $1 - S(t^* \mid x)$ within target flip horizon $t^*$ (e.g., 2h or 6h).

2. **Microstructure Intuition (Glosten-Milgrom & Kyle)**
   - **Price-fixer spoofing & thin-book distortion:** Single sellers posting multiple fake low asks mimic informed sell pressure; seller deduplication + robust `MAD` fencing act as adverse-selection filters on the visible ask curve.
   - **Effective spread as a liquidity proxy:** The relative gap $(\hat{P}_{50} - \hat{P}_{20}) / \hat{P}_{50}$ behaves like a one-sided quoted spread — wide spreads signal thin or bimodal markets where nominal discounts carry higher execution/valuation risk.
   - **Price-cut trajectories:** Observing $(P_1, t_1) \to (P_2, t_2)$ exposes seller impatience and reservation-price decay, separating forced liquidations from stagnant relists.

3. **Dual-Budget Optimal Stopping (Exalts + Gold Fee)**
   Instant Buyout imposes a **non-tradeable Gold tax** alongside liquid Exalts. Ranking opportunities purely by Exalt discount leaves Gold starved on inefficient trades. A fractional knapsack / opportunity-cost ranking prioritizes:
   $$\text{Score}_{\text{capital}}(x) = \frac{P(\text{clears} \le t^* \mid x) \cdot \mathbb{E}[\text{profit} \mid x]}{\text{gold\_fee}}$$
   subject to a configurable minimum efficiency floor (`min_exalt_per_10k_gold`).

4. **Real-Option Crafting EV (Cross-Bucket Arbitrage)**
   A listing in structural bucket $b$ (e.g., clean, 1 socket) implicitly carries an American-style conversion option into adjacent buckets $b'$ (e.g., adding a 2nd socket, slotting runes, or Vaal-corrupting across `[0.78, 1.22]`):
   $$\text{EV}_{\text{transform}}(b) = \sum_{b'} \pi(b \to b') \cdot \hat{P}_{20}(b') - c(b \to b')$$
   Comparing asking price against $\max(\hat{P}_{20}(b),\; \text{EV}_{\text{transform}}(b))$ reveals underpriced *crafting bases*, not just underpriced finished items.

### Testable Hypotheses on `floorwatch.db`
- **H1.1 (Listing-age bias slope):** Does $\log(\text{price}_{\text{exalt}}) - \hat{y}_{50}$ increase monotonically with `listing_age_hours`, and does the slope differ materially between liquid (`Threaded Light`, `Liminal Coil`) and slow high-ticket uniques?
- **H1.2 (Discount-to-clearance elasticity):** Do items verified `gone_verified` exhibit a sharp hazard-rate inflection around `discount_pct >= 0.20–0.30` compared to `<= 0%`?
- **H1.3 (Price-cut impatience signal):** Do listings with a recent price reduction (once `listing_price_history` is populated) clear significantly faster than freshly indexed listings at the same price?
- **H1.4 (Gold-fee efficiency frontier):** On real `live_events`, how much total expected Exalt profit is gained (or Gold saved) by switching the top-10 alert ranking from raw `abs_savings_exalt` to `expected_profit / gold_fee`?
- **H1.5 (Cross-bucket option value):** Do clean items systematically trade below their `socket + rune` or `Vaal` expected value in specific buckets (`skill19/20`, `sock0/1/2`)?

### Key Tools & Study Topics
- **R:** `survival` (Kaplan-Meier, Cox PH), `flexsurv` (Weibull / Log-Logistic AFT), `icenReg` (true interval-censored regression on $[L_i, R_i]$), `survminer` (diagnostic curves).
- **Python:** `lifelines` (Kaplan-Meier, Weibull AFT), `scikit-survival`, `scipy.optimize` (constrained capital/Gold optimization).
- **Literature topics:** Limit order book (LOB) microstructure, Glosten-Milgrom & Kyle models, accelerated failure time & interval-censored survival analysis, optimal stopping & real options.

### Data Prerequisites & Promotion Criteria
- **Required data:** `listings` (`indexed_at`, `last_verified_at`, `gone_verified_at`, `sold_confidence`, `lifecycle_status`, `fee_gold`, `price_exalt`, `net_price_exalt`), future `listing_price_history`, `fx_rates`, and `market_priors` (`poe2scout` daily volume). Minimum **3–7 days** of rotating `/fetch/` verifications excluding `repriced` rows.
- **Promotion gates (before replacing production heuristics):**
  - Survival model improves out-of-time **Concordance index (`C-index`)** and **integrated Brier score** over a discount-only baseline on forward splits.
  - Realized fast-vanish precision on alerts ranked by survival/Gold-efficiency strictly beats current heuristic Tier 2/3 ranking.

---

## Pathway 2 — Modern Statistical ML, Calibrated Uncertainty & Causal Representation (Modeling & Generalization)

### Core Thesis
PoE2 item pricing is a **small-to-medium (`n = 30..500`), heavy-tailed, multi-regime tabular problem** dominated by discrete structural cliffs (`skill`, `sockets`, `corrupted`, `Vaal`, `enchants`) and sparse rare affixes. Stronger inductive bias, distribution-free uncertainty calibration, and cleaner feature representations consistently beat deeper unconstrained tree ensembles.

### Mathematical & Conceptual Framing

1. **Regime-Adaptive Model Ladder**
   A single `HistGradientBoostingRegressor` struggles on `n < 80–120` (e.g., `Threaded Light` at `n = 60` showed negative CV skill `-0.079`). Evaluate a staged ladder on identical stratified splits:
   - **`n < 20`:** `pareto_only` (non-parametric order-book dominance + soft ball).
   - **`20 <= n < 120`:** Regularized **linear quantile regression** (`quantreg::rq` / `statsmodels` L1) or **monotonic GAM** (`mgcv::gam`) with structural bucket offsets — low variance, safe extrapolation.
   - **`n >= 120`:** **Monotonic GBDT** (`HistGradientBoostingRegressor`, `LightGBM`, or `CatBoost` quantile loss) capturing roll interactions (e.g., `Cast Speed × Spell Damage`), auto-gated by CV skill score.

2. **Distribution-Free Conformalized Quantile Regression (`CQR`)**
   Standard quantile regressors often under- or over-cover on skewed corrupted buckets. Following Romano et al. (2019), compute **bucket-normalized nonconformity scores** on a held-out calibration/OOF fold across `(q20, q50, q80)`:
   $$E_i = \frac{\max\!\big(\hat{q}_{\text{lo}}(x_i) - y_i,\; y_i - \hat{q}_{\text{hi}}(x_i)\big)}{\hat{\sigma}_b}$$
   Let $Q_{1-\alpha}(E)$ be the weighted empirical $(1-\alpha)$-quantile of $E_i$. Adjusted intervals:
   $$\hat{C}(x) = \big[\hat{q}_{\text{lo}}(x) - Q_{1-\alpha}(E)\,\hat{\sigma}_b,\;\; \hat{q}_{\text{hi}}(x) + Q_{1-\alpha}(E)\,\hat{\sigma}_b\big]$$
   This restores finite-sample marginal coverage *and* handles heteroscedasticity across clean vs. bricked/over-rolled Vaal buckets.

3. **Hierarchical Partial Pooling & Weak External Bayesian Priors**
   Rather than guessing `_HIER_SHRINK_M = 5.0` globally, fit variance components across buckets to estimate within-bucket noise $\sigma^2$ and between-bucket variance $\tau^2$:
   $$m_{\text{opt}} = \frac{\sigma^2}{\tau^2}, \qquad w_b = \frac{n_b}{n_b + m_{\text{opt}}}$$
   Combine sparse item pools and cold-start buckets with weak priors anchored to `poe.ninja` stash floors and `poe2scout` OHLC/volume (`market_priors`) — using separate shrinkage weights for `q50`, `q20`, and `σ`.

4. **Dense Rare Representations & PoE2 Structural Mechanics**
   - **Hidden PoE2 cliffs:** Promote verified flags (`sanctified`, `twice_corrupted`, `mutated` / *Cultivated Vaal Unique*, `fractured`, `desecrated`), canonical sorted multi-enchant keys, and corrupted Vaal `implicitMods` out of raw text/ignored dicts into structured buckets and features.
   - **Net-of-augment representation:** Pair `empty_socket_count` with `socketed_value_exalt` and keep Pareto + GBDT + scoring strictly aligned on either gross or net prices (fixing the `use_net_rune_price` mismatch).
   - **Slot-level rare pooling:** Map sparse per-`search_id` rares into dense `(league, item_slot_class)` composite vectors (`total_ele_res`, `total_all_res`, `effective_life_es`, `dps`/`pdps`/`edps`, `open_prefixes`/`open_suffixes`, `ilvl`, `socket_count`, `corrupted`).

5. **Per-Listing Additive Attribution (Marginal Ablation / `TreeSHAP`)**
   Explain every individual floor prediction in Exalts (`Bucket base + Δmod_1 + Δmod_2 + ... ≈ model_floor_exalt`) so users can spot misparsed mods, polarity errors, or Vaal anomalies directly in the detail drawer.

### Testable Hypotheses on `floorwatch.db`
- **H2.1 (Model ladder crossover):** Does penalized linear quantile / GAM outperform `HistGradientBoostingRegressor` in 5-fold CV pinball loss (`q=0.20`) on `Threaded Light` (`n = 60`) and subsampled `Liminal Coil` (`n = 40, 60, 80, 120`)?
- **H2.2 (Weighted + `CQR` coverage):** Does weighting CV metrics by `sample_weights` and replacing global `cal_shift_log` with bucket-normalized `CQR` bring per-bucket `P20` coverage into `[15%, 25%]` (and fix `use_gbdt=False` drift)?
- **H2.3 (Data-derived shrinkage):** Does Empirical-Bayes `m = σ² / τ²` (with separate `m_q50`, `m_q20`, `m_sigma`) reduce OOF pinball loss on `n = 3..10` buckets versus fixed `m = 5.0`?
- **H2.4 (Unmodeled cliffs):** Do `sanctified`, `twice_corrupted`, `mutated`, Vaal `implicitMods`, and sorted multi-enchant keys explain bimodal residual clusters in corrupted unique buckets?
- **H2.5 (Slot-pooled rares):** Once 2+ rare searches share a slot class, does composite pooling beat isolated per-`search_id` models on CV pinball loss?

### Key Tools & Study Topics
- **R:** `quantreg` (`rq`, `rqss`), `mgcv` (penalized GAMs), `grf` (generalized/quantile random forests), `lme4` (mixed-effects variance components), `brms` (hierarchical Bayesian quantiles).
- **Python:** `statsmodels` (`QuantReg`), `MAPIE` (`CQR`), `LightGBM` / `CatBoost` (native quantile + monotonic constraints), `PyMC` (hierarchical priors), `shap` (`TreeSHAP`), `scikit-learn`.
- **Literature topics:** Conformalized Quantile Regression (Romano et al., 2019), Empirical-Bayes / hierarchical partial pooling (Gelman), monotone constrained GBDTs, cooperative-game attribution (`TreeSHAP`).

### Data Prerequisites & Promotion Criteria
- **Required data:** At least 2–3 diverse items spanning `n = 60` to `n >= 400`, clean `socketed_value_exalt`/`net_price_exalt` persistence, and `sanctified`/`twice_corrupted`/`mutated`/`implicitMods` extracted.
- **Promotion gates:**
  - Strictly lower **5-fold stratified CV and forward-split pinball loss (`q=0.20`)** without degrading `MdAPE`.
  - Per-bucket `P20` coverage within **`[15%, 25%]`** (for buckets with `n >= 20`).
  - Live single-listing scoring latency remains **`< 50 ms`** locally (and attribution `< 2 ms` per hit).

---

## Pathway 3 — Systems Engineering, Observability & Decision-Support UX (Reliability & Human-in-the-Loop)

### Core Thesis
Even an optimal pricing model produces **zero realized value** if background `/live` tabs silently disconnect, concurrent extension jobs collide into GGG `429` penalties, contract mismatches slip past mocked tests, or players cannot interpret and act on an alert in **`< 2 seconds`** while playing PoE2.

### Engineering & HCI Framing

1. **Single-Coordinator Concurrency & Rate-Limit Governance**
   - Unify `bootstrapper.js`, `sold_verifier.js`, `search_client.js` (including candidate fallback loops), and future `auto_gather` behind **one shared global `RateLimitPacer`** token-bucket coordinator with a circuit breaker that hard-pauses every queue on any HTTP `429` or active penalty header.
   - Replace plain-`Set` `activeBootstrapUrls` with a **ref-counted `Map<string, number>`** so overlapping requests to the same URL never prematurely disable the `filterResponseData` self-interception guard.
   - Enforce explicit `AbortController` timeouts on every outbound request (including `tryPassiveIngest`).

2. **DOM-Observed Liveness & Query-Semantic Awareness**
   - Replace pure hit-gap heuristics (`15m` idle / `45m` stale) with a lightweight read-only `MutationObserver` in `content.js` reading PoE2's own live-search connection state (`connected | reconnecting | disconnected | unknown`) so silent WebSocket drops trigger immediately.
   - Decode `H4sI...` query JSON (and capture outgoing POST payloads for short saved IDs) into `watchlists.search_query_json`, letting the backend understand exact stat/resist filters, label searches intelligently, and explain `poe.ninja` discrepancy warnings accurately.

3. **Structured Observability & Zero-Mock Contract Verification**
   - Attach **correlation/request IDs** across `extension -> backend -> log_event` batches, snapshot `X-Rate-Limit-*-State` / `Retry-After` headers on errors/`429`s, log parser anomalies (`unmapped_hash`, `missing_price`), and record **Tier-0 suppression/dedup decision traces** (all scrubbed of secrets and `#\d{4}` discriminators).
   - Pair unit tests with minimal **unmocked cross-module contract tests** (real `FloorScorer`, `Repository`, `MarketService`, `auto_watchlist`; `MockTransport` for HTTP only) so mismatches like the earlier `pool_rows` bug fail CI immediately.
   - Add headless browser E2E checks covering ES module loading, zero console errors, tab switching, SSE updates, and modals.

4. **Closed-Loop Self-Evaluation (`live_events` ⋈ `listings`)**
   - Build an **Alert Precision Scorecard** joining alerted `live_events` against verified outcomes (`gone_verified`, `sold_confidence >= 0.65`, unsold `>24h`, cohort windows 7d/30d) while guarding against selection bias (unverified rows never count as "unsold" until checked).

5. **Sub-2-Second Decision Ergonomics & Safe Operations**
   - Structure every alert row and inline trade-page pill for instant triage: **Tier → Discount / `Deal Score` → `Confidence %` → `Fit` / `Net-of-Rune` → Exact Listing Link**, backed by progressive-disclosure `?` tooltips explaining `Top Price Drivers`, `Desired Mods`, `SNR (σ)`, and `Pareto` vs. `Model Floor`.
   - Protect operational state with rolling SQLite `.backup()` snapshots before schema migrations, `model_snapshots` pruning + orphan `.pkl` GC, persistent `app_settings` (master mute), Discord webhook retry/backoff, and champion-vs-challenger model rollback.

### Testable Hypotheses
- **H3.1 (Liveness latency):** A read-only DOM `MutationObserver` flags live WebSocket disconnects in **`< 5 seconds`**, versus `45 minutes` under hit-gap staleness alone.
- **H3.2 (Zero-collision rate governance):** Running simultaneous `bootstrap` + `verify-sold` + `autoRefresh` jobs through one global `RateLimitPacer` produces **`0` overlapping bursts** and **`0` avoidable `429`s**.
- **H3.3 (Closed-loop scorecard utility):** Joining `live_events` with `gone_verified` highlights high-false-positive buckets within **7 days**, guiding targeted threshold or bucket fixes.
- **H3.4 (Triage ergonomics):** Pairing per-listing attribution with `Confidence %`, plain-English tooltips, and narrowed `direct_trade_url` reduces user verification time and misclicks.

### Key Tools & Study Topics
- **Concurrency & Reliability:** Token-bucket / leaky-bucket schedulers, circuit breakers, ref-counted guards, Firefox MV3 `webRequest.filterResponseData` & `MutationObserver` lifecycles, SQLite online `.backup()`.
- **Observability & Testing:** Correlation IDs, structured JSON logging, redacted diagnostic bundles, Playwright / headless Firefox E2E smoke testing, contract testing.
- **HCI & Decision Support:** Progressive disclosure, glanceable numeric hierarchy, uncertainty communication (`Confidence %` alongside point estimates), alert fatigue mitigation.

### Data Prerequisites & Promotion Criteria
- **Required data:** Live DOM capture of PoE2 WebSocket connection states on both `pathofexile.com/trade2` and `pathofexile2.com/trade`; rotated `/fetch/` verification coverage on historical alerts for scorecard precision.
- **Promotion gates:**
  - **`0` dropped live hits** across simulated backend restarts (retry queue recovery).
  - **`0` cross-module contract drift** failures in unmocked integration tests.
  - **`0` console errors** in headless browser E2E across Monitor / Suggestions / Diagnostics / Import flows.
  - Measurable improvement in Tier 2/3 verified-vanish precision on the closed-loop scorecard without spiking false alarms.

---

## Cross-Pathway Synergy Map & Recommended Investigation Order

```text
[P0 Foundation]
  Pathway 3: Global Pacer + Ref-Count + Unmocked Contract Tests + DB Backups
  Pathway 2: Math/Weight Quick Wins + Weighted CV/CQR Fix + Net-of-Rune Parity
       │
       ▼
[P1 Signal & Data Quality]
  Pathway 3: Backend search_query_json + DOM ws_state + Correlation Logs
  Pathway 2: PoE2 Cliffs (sanctified/twice_corrupted/mutated/Vaal implicits)
  Pathway 1: Multi-Band Auto-Gather + Verified Sold + Price-History Table
       │
       ▼
[P2+ Compounding Intelligence]
  Pathway 2: Model Ladder (RQ/GAM/GBDT) + Per-Listing Attribution + Slot-Pooled Rares
  Pathway 1: Interval-Censored Survival AFT + Gold-Fee Frontier + Crafting EV
  Pathway 3: Closed-Loop Alert Precision Scorecard + Sub-2s UX + Champion/Challenger
```

### Recommended Sequencing
1. **Start immediately (`P0`):** Fix `use_net_rune_price` parity, weighted CV / `use_gbdt=False` calibration, the 8 math/weighting quick wins, global `RateLimitPacer`, unmocked contract tests, and DB backups — this ensures every downstream experiment measures clean ground truth.
2. **Collect 3–7 days of clean signal (`P1`):** Decode `search_query_json`, add DOM `ws_state`, extract PoE2 hidden cliffs, gather across price bands, and log `listing_price_history` + `/fetch/` interval-censored removals.
3. **Run Pathway 1 + 2 offline labs in R/Python (`P2`):** Benchmark the model ladder (`quantreg` / `mgcv` / `GBDT`), `CQR`, variance components (`m = σ²/τ²`), and survival AFT curves on forward splits — promoting only changes that beat baseline in both **OOF loss** and the **Alert Precision Scorecard**.
