# PoE2 FloorWatch — Active Study List & Research Notes

Cleaned to contain **only open, unexplored, or pending research topics** linked to [TODO.md](TODO.md). Completed study reports remain archived in:
- [STUDY_REPORT_PHASE1.md](STUDY_REPORT_PHASE1.md) (Hygiene, calibration, ablations)
- [STUDY_REPORT_PHASE2.md](STUDY_REPORT_PHASE2.md) & [STUDY_REPORT_PHASE2_SURVIVAL.md](STUDY_REPORT_PHASE2_SURVIVAL.md) (Variance components, forward-split, OSS model bake-off, survival baseline)
- [STUDY_REPORT_PHASE3_R.md](STUDY_REPORT_PHASE3_R.md) (R `4.4.1` `qgam` / `grf` / `quantreg` / `glmmTMB` / `icenReg` lab)
- [RESEARCH_PATHWAYS.md](RESEARCH_PATHWAYS.md) (Long-term cross-disciplinary reference)

---

## Study A — Tight Markets & Divine Denomination (`#1`, `#2`) {#study-a-tight-markets-and-divine-denomination}

**Observed Evidence (`floorwatch.db`, `1 divine = 370 ex`):**
- *Kalandra's Touch* (`n = 155`, `0` rolled mods): P20–P80 = `53.8–55.0 div` (`19,922–20,350 ex`), **`IQR / P50 = 2.1%`**, `70%` priced in Divines, `0%` in Exalts. A single `47 div` outlier pulled `pareto_floor` down `7 div` while `σ` clamped to `_MIN_SIGMA = 0.03`.
- *Rite of Passage* (`n = 519`): `99.4%` priced in Divines (`172–252 div`), rendered in unreadable `63,640–93,240 ex`.

**Research & Design Questions:**
1. **Regime detector:** Formalize tight-market detection (`IQR / P50 < 0.12` or `len(stat_hashes) == 0`) vs. wide roll-driven markets (`IQR / P50 > 1.0`).
2. **Robust commodity Pareto:** Compare 2nd-cheapest, 3rd-cheapest, and P10 trimmed Pareto floor on zero-mod/tight items so 1 sniped or troll listing never collapses `effective_floor`.
3. **Tick-aware thresholds & SNR:** Prevent `σ = 0.03` from inflating `SNR` on normal `1 div` bid-ask ticks; calibrate tight-market `Auto-Suggest` presets in Divine ticks (`>= 2 div` / `3–4%` for T1, `>= 3–5 div` for T2/T3).
4. **Currency UX:** Keep all DB columns and ML math in Exalts; convert display & threshold inputs dynamically via live league `divine` rate (`auto` when median `>= 2.5 div` or `>= 50%` Divine-listed, with manual `div` / `ex` override).

---

## Study B — Randomized-Mod Premiums & Breakpoints (`#3`, `#4`) {#study-b-randomized-mod-premiums-and-breakpoints}

**Observed Evidence (`floorwatch.db` + cached `poe.ninja` `UniqueAccessories` JSON — *Grip of Kulemak*, `n = 114`, `61` distinct randomized mods):**
- Price spans `9 ex` → `22,200 ex` (`60 div`), yet ~93% of `X[:, :61]` is `NaN`.
- **Bonus API discovery:** `poe.ninja`'s `stash/current/item/overview` already marks each modifier on uniques with **`"optional": true/false`** — letting us automatically detect randomized-mod uniques (*Grip of Kulemak*, etc.) and separate fixed vs. pool mods without manual config!
- **Critical bug identified:** `SimpleImputer(strategy="median")` replaces `NaN` (absent mod) with the **median roll** of that mod, making a `16 ex` ring *without* `#% increased Intelligence` look identical to a `2,960 ex` ring *with* it.
- Meanwhile `mod_weights` only measures roll correlation *within present rows*, completely ignoring massive presence premiums (`You & Allies Chaos Res`: `15 div`, `% Int`: `8 div`, `Extra Cold`: `8 div`, `% Max ES`: `3 div` vs. `16 ex` junk mods).

**Research & Design Questions:**
1. **Imputation fix:** Separate presence from roll magnitude for sparse mods (missing rate `> 10%`) — never median-impute absent modifiers across randomized-mod pools, corrupted implicits/enchants, or rares.
2. **Out-of-fold Empirical-Bayes Presence Premiums (small-`n` solution):**
   - For each mod/enchant `h`, estimate shrunk log-price lift over baseline:
     $$\hat{\delta}_h = \frac{n_h}{n_h + k} \cdot (\text{median}(y \mid h \text{ present}) - \text{median}(y \mid h \text{ absent}))$$
   - Test `k ∈ {3, 5, 8}` via 5-fold CV (strictly fit inside each fold to prevent target leakage!) on *Grip of Kulemak* and rare pools.
   - Compare dense summary features (`sum_mod_premium_log`, `max_mod_premium_log`, `chase_mod_count`) vs. L1/L2 regularized additive quantile regression (`LinearQuantileModel` on binary presence + roll offsets).
3. **Price-Jump Breakpoint Detection:**
   - Detect exact discrete thresholds (e.g., `+X` Spell Skills, `T1 Spirit`, Vaal over-cap `12% → 13% → 14% → 15%`) via monotonic step-change / isotonic / recursive single-split gain on `log(price)`.
   - Benchmark adding `above_breakpoint` indicators to the model and displaying discovered breakpoints on the Stat Price Curve chart.

---

## Study C — Public Market API Research: Volume, Currency Pairs & Historical Averages (`#5`) {#study-c-public-market-trend-fusion}

**Verified Live API Capabilities (audited directly from `static_trade_cache` + `poe.ninja` / `poe2scout` specs):**

| Public API Source | Item Scope | Real Trade Volume & Currency Pairs? | Historical Trend / Fields Available |
| :--- | :--- | :--- | :--- |
| **`poe.ninja` Exchange API** (`exchange/current/overview` & `/details`) | Currency, Runes, Soul Cores, Idols, Fragments, Essences, Omens | **YES — Official GGG Currency Exchange completed trades!** Exposes `volumePrimaryValue`, **`maxVolumeCurrency`**, **`maxVolumeRate`** (already in our downloaded JSON, not yet stored!). | 7-day `sparkline` (`totalChange` + daily % array) + per-pair exchange volumes. |
| **`poe.ninja` Stash Equipment API** (`stash/current/item/overview`) | Unique Weapons, Armours, Accessories, Flasks, Charms, Jewels | **NO completed trade pairs** (GGG Currency Exchange does not list unique equipment; values are estimated from Trade API listings). | `primaryValue` (in Divines), `listingCount` (supply depth), 7-day `sparkLine`, and **`explicitModifiers[].optional`** (auto-identifies randomized-mod uniques!). |
| **`poe2scout` Daily History API** (`Items/{itemId}/DailyStatsHistory`) | All PoE2 Uniques & Currencies | Supply-side daily `Volume` (listing count per day), not completed trade receipts. | 14–30 day daily `Average` / OHLC price history + daily `Volume` trajectory (e.g., *Rite of Passage* `355 ex → 61,661 ex`, `Volume: 8 → 229`). |

**Statistical Hypothesis & Promotion Gate (Study BEFORE Promoting to Production):**
1. **Exchange currency-pair & liquidity features:** Persist `maxVolumeCurrency`, `maxVolumeRate`, and `volumePrimaryValue` from `poe.ninja` Exchange into `market_priors` so `RuneValuer` and FX know each rune/currency's real liquidity and dominant trading pair (discounting illiquid low-volume runes).
2. **Unique item currency-pair detection (Hybrid):** Because Unique equipment has no GGG Currency Exchange pair API, derive each unique's dominant trading currency (`div` vs `chaos` vs `ex`) directly from our pooled `listings.price_currency` share + `poe.ninja` `primaryValue >= 2.5 div`.
3. **Trend-adaptive time decay & anchor test (Offline Backtest):** Using 5-fold chronological forward splits on our live DB, test whether:
   - Shortening training half-life (`48h → 18–24h`) when `poe.ninja`/`poe2scout` `abs(trend_7d_pct) >= 15%` reduces forward pinball loss on crashing/spiking items (*Threaded Light* `-19.2%`, *Rite of Passage* `+59.3%` 14d).
   - Adding external **daily trend slope (`trend_7d_pct`)** and **supply ratio (`local_n / ninja_listingCount`)** improves deal confidence / drift detection on commodity items (*Kalandra's Touch*) while **verifying it does NOT bias** roll-driven uniques (*Grip of Kulemak*, Vaal *Threaded Light*) where the public average only reflects the `1 ex` / `15 ex` base floor.
   - **Promotion rule:** Only promote a public-API parameter into production scoring if offline CV/forward-split beats our current baseline with statistically consistent pinball/precision gain.

---

## Study D — Survival, Clearing & Sales Calibration (`#7`, `#8`, `#10`) {#study-d-survival-clearing-and-sales-calibration}

**Current Status:**
- Pool-aware `Verify Sold` and `#1 vs #3` scoring (`0.98` flip, `0.95` price-cut-then-vanish, `0.90/0.65` buyout, `0.20` batch-delist guard, `0.15/0.35` overpriced pull) are live in production, and auto-repricing already caught `7` reprices on *Kalandra's Touch*.
- However, `gone_verified` is still `0` until extension `v1.2.0` (with Periodic Sweep) is installed and runs across active pools.

**Study Plan (Unblocked at `>= 50` `gone_verified` + `repriced` rows):**
1. Re-export anonymized CSVs via `python studies/export_lab_data.py` and re-run `studies/r/03_survival_and_clearing.R` (`icenReg` interval-censored AFT + `cmprsk` Fine-Gray competing risks separating `sold` vs. `repriced` vs. `delisted`).
2. Audit whether `sold_confidence` tiers (`0.98`, `0.95`, `0.90`, `0.65`, `0.20`, `0.15`) and 1-click user feedback labels (`Bought` / `Already Sold`) calibrate cleanly against real clearing rates.
3. Decide whether a live **"6h Sell Probability"** WebUI badge passes the promotion gate.

---

## Study E — Retraining Cadence & Thin-Bucket Refinements (`#6`, `#9`) {#study-e-retraining-cadence-and-thin-bucket-refinements}

1. **Automated Retraining Cadence:** Currently models only retrain automatically on bootstrap, first passive `n >= 20`, or `>= 10%` core FX swings (every 2h check). Study an optimal background cadence (e.g., retrain when `>= 25%` new listings arrive or drift flags fire, guarded by Champion-vs-Challenger with a `>= 2h` cooldown).
2. **Age-Adjusted Thin-Bucket Baselines:** Phase 3 R Study 2 showed age-adjusting thin buckets (`n <= 10`) cut pinball `-18.2%` on *Threaded Light*; benchmark a pure-Python age-adjusted residual offset for thin buckets while keeping nonparametric Henderson EB overall.
3. **Split-Conformal Coverage Guarantees:** Evaluate whether finite-sample split-conformal calibration tightens `q=0.20` coverage on fragmented `n = 20..120` pools without sacrificing pinball skill.
