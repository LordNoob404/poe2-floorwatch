# Phase 3 Offline Statistical Lab Report (R `4.4.1` / RStudio)

**Snapshot:** Anonymized read-only export of `backend/data/floorwatch.db` (`3,483` deduplicated listings, `11,172` tidy mod rows, `2,775` live events, `209` price-history entries across 4 pools: `Threaded Light`, `Rite of Passage`, `Liminal Coil`, `Alpha's Howl`).  
**Reproducibility:** Run `python studies/export_lab_data.py` followed by `studies/r/01_*.R`–`03_*.R` or open `studies/r/floorwatch_lab.Rproj` in RStudio and Knit `04_report.Rmd` (`studies/r/output/report.html`).

---

## Executive Summary & Promotion Gate

| Study | R Tooling Evaluated | Key Empirical Finding | Production Verdict |
| --- | --- | --- | --- |
| **1. Quantile GAMs & Forests** | `quantreg::rq`, `qgam`, `grf::quantile_forest` | `Threaded Light` exhibits an exact **~14.5× per-point exponential Vaal cliff** (`12→13→14→15%`). `grf` gained **+38.1% skill** on `Threaded Light` (`MdAPE 2.1%`) and **+5.3%** on `Rite of Passage`, while `quantreg::rq` won on fragmented pools (`Alpha's Howl +4.0%`, exact **`19.9%–20.7%` coverage** on all 4 pools). | **Keep Offline / Targeted Follow-Up:** Keep `sklearn HGBDT` as primary; benchmark adding a pure-Python **Linear Quantile (`scipy.optimize.linprog` HiGHS)** tier for `n = 20..120` fragmented pools and discrete Vaal-step features for `Threaded Light`-type hockey-stick cliffs. |
| **2. Heavy-Tail Hierarchy** | `glmmTMB (t_family)`, `lme4`, Henderson EB | PoE2 log-prices are strongly heavy-tailed ($\Delta\text{AIC} = -2,013$ on `Rite of Passage`, $\nu = 1.12$; $-197$ on `Alpha's Howl`, $\nu = 0.78$). Yet **symmetric** Student-$t$ over-stretches the *left* `q=0.20` tail — our nonparametric **Henderson EB beat both Gaussian and Student-$t$ on 4/4 pools overall** (`0.0220` vs `0.0232`/`0.0432` on `Rite of Passage`). On `Threaded Light`'s thin buckets (`n <= 10`, $\nu = 6.88$), age-adjusted Student-$t$ beat Henderson (`0.558` vs `0.682`, `-18.2%`). | **Keep Current Henderson EB (Do NOT replace with symmetric Student-$t$):** Validates our nonparametric asymmetric floor design! Consider age-adjusting thin-bucket baselines in Python as a low-risk refinement. |
| **3. Survival & Clearing** | `survival`, `flexsurv`, `icenReg`, `cmprsk` | Log-rank test across price bands is highly significant ($\chi^2 = 46.70$, $p = 4.03 \times 10^{-10}$), and Log-Logistic AFT beats Weibull ($\Delta\text{AIC} = -34.9$). However, **all `623` current fast events are `removed_fast` window disappearances (`0` `gone_verified`, `0` `repriced`)**, confounding the price-ratio slope (`log_ratio = -0.148`). | **Hold Promotion:** Do **not** add a live *"6h Sell Probability"* WebUI badge yet. Re-run `03_survival_and_clearing.R` once `Verify Sold` accumulates `>= 50` `gone_verified` + `repriced` rows so `icenReg` & `cmprsk` measure true sales instead of search-window churn. |

---

## Study 1: Quantile GAMs (`qgam`), Linear QR (`quantreg`), and Quantile Forests (`grf`)

### 5-Fold Stratified Cross-Validation (`q = 0.20`, 95th-percentile troll-trimmed)

| Pool | $n$ | `bucket_p20` Pinball | `quantreg_rq` Pinball (Skill / Cov) | `qgam_spline` Pinball (Skill / Cov) | `grf_qforest` Pinball (Skill / Cov) |
| --- | ---: | ---: | --- | --- | --- |
| **Threaded Light** | 1,719 | `0.3460` | `0.3450` (`+0.2%` / `20.5%`) | `0.3030` (`+12.4%` / `17.7%`) | **`0.2140`** (`+38.1%` / `49.4%`, MdAPE `2.14%`) |
| **Rite of Passage** | 763 | `0.0174` | `0.0173` (`+1.0%` / `19.9%`) | `0.0174` (`+0.1%` / `17.4%`) | **`0.0165`** (`+5.3%` / `24.9%`) |
| **Liminal Coil** | 406 | `0.2540` | **`0.2540`** (`+0.2%` / `20.4%`) | `0.2580` (`-1.5%` / `15.5%`) | `0.3270` (`-28.4%` / `50.5%`) |
| **Alpha's Howl** | 314 | `0.1740` | **`0.1670`** (`+4.0%` / `20.7%`) | `0.1770` (`-1.6%` / `14.3%`) | `0.2090` (`-20.2%` / `42.7%`) |

### `Threaded Light` — Exact Live Vaal Corruption Cliff (`explicit.stat_2412053423`)

| Spell Dmg / 10 Spirit | $n$ | Empirical P20 (ex) | Empirical P50 (ex) | Regime |
| ---: | ---: | ---: | ---: | --- |
| 8%–10% | 743 | `1.0` | `1.0` | Clean floor |
| 11% | 155 | `1.0` | `2.0` | Clean floor |
| **12%** | 750 | **`14.7`** | **`29.4`** | Clean max (`+14.7×` jump) |
| **13%** | 50 | **`50.0`** | **`365.8`** | Vaal over-roll (`+12.5×` P50 jump) |
| **14%** | 92 | **`731.6`** | **`731.6`** | Vaal over-roll (`+14.6×` P20 jump) |
| **15%** | 36 | **`10,608.2`** | **`12,437.2`** | Vaal over-roll (`+14.5×` P20 jump) |

**Takeaway:** Linear models cannot fit a flat `8..11%` floor followed by `~15×` per-point exponential jumps (`12..15%`), which is why tree/spline methods dominate `Threaded Light`. Conversely, on highly fragmented multi-bucket pools (`Liminal Coil` 52 buckets, `Alpha's Howl` 54 buckets), unregularized quantile forests overfit while linear QR holds near-perfect **`20%` calibration (`19.9%–20.7%`)**.

---

## Study 2: Heavy-Tail Student-$t$ Hierarchical Models (`glmmTMB`)

Evaluated on **untrimmed** listings (`age <= 14d`) to stress-test robustness against troll asks without manual MAD cutoffs:

| Pool | $n$ | Thin Rows ($n \le 10$) | Henderson ICC / $\hat{m}$ | Student-$t$ $\nu$ | $\Delta\text{AIC}_{t-\text{Gauss}}$ | All-Row Pinball (Hend / Gauss / $t$) | Thin-Bucket Pinball (Hend / Gauss / $t$) |
| --- | ---: | ---: | --- | ---: | ---: | --- | --- |
| **Threaded Light** | 1,827 | 109 | `0.616` / `0.623` | `6.88` | `-138.7` | **`0.3893`** / `0.4251` / `0.4362` | `0.6816` / `0.5713` / **`0.5577`** |
| **Rite of Passage** | 803 | 13 | `0.534` / `0.871` | `1.12` | **`-2,012.8`** | **`0.0220`** / `0.0432` / `0.0232` | **`0.2569`** / `0.3029` / `0.2756` |
| **Liminal Coil** | 438 | 71 | `0.738` / `0.356` | `0.10` | `NA` | **`0.3226`** / `0.3625` / `1.8788` | `0.7440` / **`0.6468`** / `3.6789` |
| **Alpha's Howl** | 343 | 96 | `0.618` / `0.617` | `0.78` | `-197.4` | **`0.2150`** / `0.2828` / `0.3689` | **`0.3602`** / `0.4227` / `0.5208` |

**Takeaway:** PoE2 bucket log-prices have extreme **one-sided right tails** (troll asks), not symmetric Student-$t$ tails. Fitting a symmetric Student-$t$ shifts `q=0.20` far too low when $\nu \lesssim 1$. Our production **nonparametric Henderson EB quantile shrinkage** won **4 out of 4 pools overall** and should remain our core hierarchical estimator.

---

## Study 3: Survival & Clearing-Time Analysis (`survival`, `flexsurv`, `icenReg`)

- **Cohort:** `2,630` listings across the 2 pools with active disappearance tracking (`Threaded Light`: `461` `removed_fast`, `Rite of Passage`: `162` `removed_fast`; `Alpha's Howl` & `Liminal Coil` excluded from AFT because `0–5` refreshes would introduce Simpson's Paradox confounding).
- **Findings:**
  - Log-rank test across price-to-P20 bands: $\chi^2 = 46.70$, $p = 4.03 \times 10^{-10}$.
  - **Log-Logistic AFT** (`AIC = 5,323.1`) decisively beats Weibull (`AIC = 5,358.0`, $\Delta\text{AIC} = -34.9$).
  - `corrupted` carries a strong negative AFT coefficient (`-1.139`, 95% CI `[-1.564, -0.714]`), indicating much faster turnover/churn than clean listings.
  - **Crucial Data-Quality Catch:** Because `0` rows are currently `gone_verified` or `repriced`, all `623` events are `removed_fast` (top-50 search-window truncation). That makes AFT `log_ratio` slightly negative (`-0.148`, 95% CI `[-0.262, -0.033]`), because listings near/above the top-50 window cutoff cycle in and out of the search window regardless of sales.
- **Next Action:** Once `Verify Sold` accumulates `>= 50` verified `gone_verified` + `repriced` transitions, re-export (`python studies/export_lab_data.py`) and re-run `03_survival_and_clearing.R` — the built-in `icenReg::ic_par` (interval-censored) and `cmprsk::cuminc` (competing risks) branches will activate automatically.
