# Phase 2 Study Report — Right-Censored Survival Analysis & Alert Precision

> **Snapshot UTC:** `2026-12-26T18:25:36.960487+00:00` | **DB Mode:** Read-only URI (`PRAGMA query_only = ON`) | **PII:** Fully anonymized (zero account names, tokens, or URLs).

## 1. Executive Summary

- **Dataset:** `2815` raw rows → **`2688` unique listings** (`2688` priced with `indexed_at` & `fx_status='ok'`); `87` cross-watchlist `gone_at` conflicts resolved preferring earliest removal; `213` gone rows still carry `lifecycle_status='active'`.
- **Events:** `808` non-repriced gone (`30.1%`), `656` `estimated_sold=1`, `506` `removed_fast`, `0` `repriced` excluded.
- **Log-rank (4 discount bands):** `chi2 = 16.87` (`df=3`, `p=7.51e-04`); **Discounted (`<-10%`) vs Overpriced (`>+10%`):** `chi2 = 0.14` (`p=0.7084`).
- **Weibull AFT (primary):** `beta_price = +0.016` (`-30%` clears **`1.01x` faster**; pool-FE `beta_price = +0.036` → **`1.01x`**; raw `log_rel_price` spans `[-5.88, 12.75]` due to unmodeled roll tiers). **Shape `k = 0.558`** (`95% CI [0.529, 0.589]`, `H0: k=1` `p=< 1e-12`), **Harrell's C = `0.598`**.
- **Corruption & Gold Fee:** `corrupted` clears **`2.17x` faster** (`p=1.09e-08`); raw `beta_fee = +0.925` drops to **`+0.176`** after pool FE (`fee_gold` is mostly a base-type constant across pools).
- **Verification window:** `13.4h` elapsed since `2026-12-26T04:58:52.968954+00:00`; `40` rows have `last_verified_at` and **`0`** have `gone_verified_at`.

## 2. Data Preparation & Interval-Censoring Check

- Bucket P50 per `pool || skill|sock|corr|primary_enc` (`n >= 5`); `62` rows fell back to pool median P50. `fee_gold` median = `4,746g` (`16` missing imputed to median).
- Interval-censoring width `[last_seen_at, gone_at]` (gone rows): median **`0.46h`**, mean **`0.88h`**, P90 **`1.35h`**.

## 3. Kaplan-Meier Survival Curves & Log-Rank Tests

> Cumulative clearing probability `1 - S(t)` ± Greenwood SE. `*` = beyond stratum max time. `NR` = median not reached.

| Stratum | n | Events | Median T | Clear 1h | Clear 6h | Clear 24h | Clear 72h |
|---|---:|---:|---:|---:|---:|---:|---:|
| Deep Discount (< -30%) | 270 | 83 | 82.2h | 13.8% ±2.4 | 33.8% ±3.4 | 40.6% ±4.0 | 49.4% ±5.0 |
| Below Floor (-30% to -10%) | 50 | 9 | > 153h (NR) | 12.9% ±4.9 | 19.8% ±5.9 | 19.8% ±5.9 | 19.8% ±5.9 |
| Near Typical (-10% to +10%) | 1292 | 420 | 68.9h | 6.7% ±0.7 | 13.3% ±1.0 | 32.8% ±1.7 | 51.1% ±2.3 |
| Overpriced (> +10%) | 1076 | 296 | 67.9h | 14.4% ±1.2 | 27.8% ±1.5 | 37.2% ±2.3 | 51.8% ±3.5 |

**By Pool (`n >= 20`):**

| Pool | n | Events | Median T | Clear 1h | Clear 6h | Clear 24h | Clear 72h |
|---|---:|---:|---:|---:|---:|---:|---:|
| Threaded Light | 1653 | 590 | 36.3h | 14.2% ±0.9 | 25.1% ±1.1 | 45.9% ±1.8 | 66.3% ±2.4 |
| Rite of Passage | 548 | 4 | > 80h (NR) | 0.8% ±0.4 | 0.8% ±0.4 | 0.8% ±0.4 | 0.8% ±0.4 |
| Liminal Coil | 438 | 199 | 115.2h | 7.1% ±1.2 | 23.7% ±2.0 | 28.7% ±2.2 | 38.7% ±2.6 |
| Unidentified Twisted Wand | 30 | 14 | 105.1h | 0.0% ±0.0 | 3.3% ±3.3 | 10.1% ±5.5 | 30.5% ±9.1 |

**By Corruption & Gold Fee (median split):**

| Stratum | n | Events | Median T | Clear 1h | Clear 6h | Clear 24h | Clear 72h |
|---|---:|---:|---:|---:|---:|---:|---:|
| Clean | 1975 | 545 | 86.6h | 10.4% ±0.7 | 17.0% ±0.9 | 31.7% ±1.5 | 47.1% ±2.0 |
| Corrupted | 713 | 263 | 37.0h | 10.9% ±1.3 | 32.2% ±1.9 | 45.8% ±2.5 | 63.9% ±3.4 |
| Low Fee (<= 4,746g) | 1398 | 506 | 39.7h | 13.8% ±1.0 | 24.1% ±1.2 | 44.6% ±1.9 | 62.8% ±2.5 |
| High Fee (> 4,746g) | 1290 | 302 | 111.8h | 6.6% ±0.8 | 17.4% ±1.2 | 24.5% ±1.6 | 38.9% ±2.4 |

| Log-Rank Comparison | chi2 | df | p-value |
|---|---:|---:|---:|
| 4 Discount Bands (overall) | 16.87 | 3 | 7.51e-04 |
| Discounted (`<-10%`) vs Overpriced (`>+10%`) | 0.14 | 1 | 0.7084 |
| Clean vs Corrupted | 33.42 | 1 | 7.44e-09 |
| Low Fee vs High Fee | 52.59 | 1 | < 1e-12 |

## 4. Right-Censored Weibull AFT MLE

Model: `log(T) = beta_0 + beta_price * log_rel_price + beta_corr * corrupted + beta_fee * log1p(fee_gold/1000) + sigma * W`.

| Parameter | beta | SE | z | p-value | Accel. Factor `exp(beta)` |
|---|---:|---:|---:|---:|---:|
| `intercept` | +2.7471 | 0.2396 | +11.47 | < 1e-12 | 15.597 |
| `log_rel_price` | +0.0165 | 0.0265 | +0.62 | 0.5336 | 1.017 |
| `corrupted` | -0.7748 | 0.1355 | -5.72 | 1.09e-08 | 0.461 |
| `log1p(fee_gold/1000)` | +0.9253 | 0.1047 | +8.84 | < 1e-12 | 2.523 |

- **Weibull shape `k = 1/sigma`:** `0.5583` (`sigma = 1.7912`, 95% CI `[0.5293, 0.5889]`, `H0: k=1` `p=< 1e-12`). `k < 1` confirms decreasing hazard with age (stale listings die slower / adverse selection).
- **Log-likelihood:** `-3772.48` | **Converged:** `True` | **Harrell's C-index:** `0.5982`.

**Sensitivity Checks:**

| Specification | n | Events | beta_price | beta_corr | beta_fee | Shape k | C-index |
|---|---:|---:|---:|---:|---:|---:|---:|
| Primary (`gone_non_repriced`, `gone_at - idx`) | 2688 | 808 | +0.016 | -0.775 | +0.925 | 0.558 | 0.598 |
| Interval midpoint (`0.5*(last+gone) - idx`) | 2688 | 808 | +0.021 | -0.802 | +0.987 | 0.514 | 0.605 |
| Strict `estimated_sold = 1` | 2688 | 656 | -0.042 | -1.401 | +1.219 | 0.471 | 0.601 |
| Strict `removed_fast` only (99% Threaded Light!) | 2688 | 506 | -0.041 | -1.371 | +6.470 | 0.474 | 0.703 |
| Clipped `log_rel_price` in `[-1.5, +1.5]` | 2688 | 808 | -0.109 | -0.789 | +0.915 | 0.560 | 0.593 |
| Pool fixed-effects (`+ LC, RoP`) | 2688 | 808 | +0.036 | -0.598 | +0.176 | 0.534 | 0.616 |
| Standalone `Threaded Light` | 1653 | 590 | +0.015 | -0.589 | +0.994 | 0.551 | 0.529 |
| Standalone `Liminal Coil` | 438 | 199 | +0.099 | +0.351 | -5.853 | 0.504 | 0.556 |

**Model-Implied Sell-Through Probabilities (Clean, median fee, primary fit):**

| Discount vs P50 | Median Clear T | P(≤ 1h) | P(≤ 6h) | P(≤ 24h) | P(≤ 72h) |
|---|---:|---:|---:|---:|---:|
| -40% | 40.4h | 8.4% | 21.2% | 40.4% | 61.6% |
| -30% | 40.6h | 8.4% | 21.2% | 40.4% | 61.5% |
| -15% | 40.7h | 8.4% | 21.2% | 40.3% | 61.5% |
| +0% | 40.8h | 8.4% | 21.2% | 40.3% | 61.4% |
| +20% | 40.9h | 8.4% | 21.1% | 40.2% | 61.3% |

## 5. Closed-Loop Alert Precision Scorecard (`live_events` ⋈ `listings`)

Joined `2080` `live_events` deduplicated to **`1955` latest events** per `(search_id, listing_id)`.

| Tier | n | Dispatched | Gone % | Est. Sold % | Fast % | Clear ≤6h (idx) | Clear ≤6h (rcv) | Unsold >24h % | Med T (idx) | Med T (rcv) | Med Discount |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| T0 | 1916 | 3 | 20.7% | 18.0% | 16.0% | 16.1% | 18.3% | 8.7% | 0.9h | 0.8h | -41.6% |
| T1 | 13 | 12 | 53.8% | 53.8% | 38.5% | 53.8% | 53.8% | 7.7% | 0.7h | 0.7h | +61.0% |
| T2 | 6 | 0 | 100.0% | 100.0% | 100.0% | 0.0% | 100.0% | 0.0% | 14.5h | 0.3h | +44.1% |
| T3 | 20 | 12 | 20.0% | 20.0% | 15.0% | 5.0% | 20.0% | 5.0% | 9.4h | 0.3h | +95.0% |

## 6. Key Caveats & Recommendations

### Caveats
- **Short window & unverified removals:** `13.4h` of live captures; `0` `gone_verified_at` and `40` `last_verified_at`. Removals mix real sales with seller delists/tab moves.
- **Unmodeled roll-tier variance masks price elasticity:** Raw `bucket_p50` ignores explicit rolls (e.g., `Threaded Light` spell-dmg roll spans orders of magnitude), inflating `log_rel_price` variance and pulling `beta_price` toward zero. Re-fit against **model-predicted `log(price / pred_p50)`** once logged on ingest.
- **Pool confounding & `lifecycle_status` gap:** `fee_gold` is nearly constant within each pool (`beta_fee` collapses under pool FE and swings wildly standalone), and `213` gone rows remain `lifecycle_status='active'` (making `removed_fast` effectively `Threaded Light`-only).
- **Left-truncation & small alert tiers:** Older surviving listings over-represent slow clears (reinforcing `k < 1`); `T1=13`, `T2=6`, `T3=20` require `n >= 50` for tight precision bounds.

### Recommendations
1. **Survival-calibrated `Deal Score`:** Re-fit Weibull AFT on **model residual `log(price / model_p50)`** with pool intercepts, then rank by `expected_profit_exalt * P(clear <= 6h) / (fee_gold / 10000)`.
2. **Automated gentle `/fetch/` verification:** Run a paced batch (20–40 rows every 15–30m via the shared `RateLimitPacer`) prioritizing `T1–T3` alerts and `removed_fast` rows to populate `gone_verified_at`.
3. **Sync `lifecycle_status` & cross-watchlist `gone_at`:** Propagate removals across duplicate `listing_id`s and always update `lifecycle_status` when setting `gone_at`.
4. **Track price cuts & left-truncation:** Store append-only `listing_price_history` and fit left-truncated likelihood (`S(t_obs)/S(t_enter)`) once multi-day cohorts accumulate.
5. **Surface Alert Precision in Diagnostics:** Embed this deduplicated tier scorecard (with 7d/30d cohorts) to gate future model promotions.
