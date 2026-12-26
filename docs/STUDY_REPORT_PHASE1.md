# PoE2 FloorWatch — Phase 1 Offline Studies Report

> **Generated (UTC):** `2026-12-26T18:20:22.059624Z`  
> **Database:** `backend/data/floorwatch.db` (strictly read-only URI `mode=ro`, `PRAGMA query_only=ON`; `.pkl` written to tempdir only)  
> **DB Totals:** `2783` listings (`2783` `fx_status='ok'`), `8` watchlists  
> **Pools (`n >= 50`):** Threaded Light (`n=1643`), Liminal Coil (`n=438`), Rite of Passage (`n=526`)  
> **Privacy:** All seller identifiers (`account_name`, tokens, URLs) hashed/stripped in memory.

---

## Study 1 — Data Hygiene, Distributions & Corruption Marginal Cost Audit

### Threaded Light

- **Rows:** 1651 DB rows → **1643 unique `listing_id`s** (8 cross-watchlist dupes).
- **Lifecycle:** active=1055, gone=588 (`removed_fast`=501, `removed_slow`=89, `estimated_sold`=501).
- **Filters:** no-buyout=0, unid=0, age>336h=0, socketed>0=132, **3.5×MAD trim:** 76 trimmed (`158.1–345,439.1 ex`), **clean `n`=1567**.
- **Currency mix:** `exalted` 724 (44.1%), `chaos` 502 (30.6%), `divine` 315 (19.2%), `regal` 97 (5.9%), `chance` 2 (0.1%), `perfect-regal-orb` 1 (0.1%).
- **Clean span (ex):** min `1.0` | P20 `1.0` | P50 `14.0` | P80 `56.1` | max `170,112.0`.

| Bucket (`n >= 5`) | n | P20 (ex) | P50 (ex) | P80 (ex) | P80/P20 | IQR (ex) | MAD_log | Flags |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `skill0|sock0|corr0|enc:none` | 901 | 1.0 | 1.0 | 28.0 | 28.0× | 27.0 | 0.06 | **CLIFF >10×** |
| `skill0|sock1|corr0|enc:none` | 108 | 1.0 | 1.0 | 28.0 | 28.0× | 27.0 | 0.00 | **CLIFF >10×** |
| `skill0|sock2|corr1|enc:none|vaal:plain` | 97 | 10.2 | 14.0 | 42.1 | 4.1× | 28.0 | 1.03 | high_disp |
| `skill0|sock1|corr1|enc:none|vaal:mixed` | 80 | 325.8 | 688.4 | 1,032.6 | 3.2× | 688.4 | 0.60 | — |
| `skill0|sock1|corr1|enc:none|vaal:over` | 65 | 344.2 | 688.4 | 1,789.8 | 5.2× | 1,032.6 | 1.03 | high_disp, vaal:over |
| `skill0|sock1|corr1|enc:none|vaal:plain` | 64 | 1.6 | 6.0 | 14.0 | 8.8× | 11.0 | 1.26 | high_disp |
| `skill0|sock1|corr1|enc:enchant.stat_2974417149|vaal:plain` | 43 | 14.0 | 28.7 | 313.1 | 22.3× | 189.3 | 1.82 | **CLIFF >10×**, high_disp, enchant |
| `skill0|sock2|corr0|enc:none` | 32 | 1,063.2 | 1,721.0 | 2,684.8 | 2.5× | 1,111.0 | 0.50 | — |
| `skill0|sock1|corr1|enc:enchant.stat_4015621042|vaal:plain` | 20 | 8.4 | 14.0 | 28.0 | 3.3× | 8.0 | 0.58 | enchant |
| `skill0|sock3|corr1|enc:none|vaal:plain` | 20 | 2,340.6 | 2,753.6 | 2,753.6 | 1.2× | 86.0 | 0.00 | — |
| `skill0|sock1|corr1|enc:enchant.stat_1050105434|vaal:plain` | 20 | 6.0 | 14.0 | 28.2 | 4.7× | 22.0 | 1.16 | high_disp, enchant |
| `skill0|sock0|corr1|enc:none|vaal:over` | 16 | 56.1 | 624.7 | 1,721.0 | 30.7× | 1,517.7 | 1.51 | **CLIFF >10×**, high_disp, vaal:over |
| `skill0|sock0|corr1|enc:none|vaal:mixed` | 13 | 40.0 | 344.2 | 2,340.6 | 58.5× | 648.4 | 3.19 | **CLIFF >10×**, high_disp |
| `skill0|sock2|corr1|enc:none|vaal:mixed` | 10 | 3,304.3 | 25,815.0 | 37,862.0 | 11.5× | 30,978.0 | 2.00 | **CLIFF >10×**, high_disp |
| `skill0|sock1|corr1|enc:none|vaal:bricked` | 9 | 2.2 | 6.0 | 11.6 | 5.3× | 7.0 | 1.03 | high_disp |
| `skill0|sock2|corr1|enc:enchant.stat_1050105434|vaal:plain` | 7 | 344.2 | 688.4 | 1,032.6 | 3.0× | 688.4 | 0.60 | enchant |
| `skill0|sock2|corr1|enc:enchant.stat_2974417149|vaal:plain` | 6 | 280.5 | 688.4 | 1,376.8 | 4.9× | 822.3 | 1.18 | high_disp, enchant |
| `skill0|sock0|corr1|enc:enchant.stat_2974417149|vaal:plain` | 6 | 1.0 | 2.5 | 9.0 | 9.0× | 6.2 | 1.33 | high_disp, enchant |
| `skill0|sock0|corr1|enc:enchant.stat_4015621042|vaal:plain` | 6 | 3.0 | 28.0 | 140.2 | 46.7× | 109.9 | 2.60 | **CLIFF >10×**, high_disp, enchant |
| `skill0|sock0|corr1|enc:enchant.stat_1050105434|vaal:plain` | 6 | 4.0 | 24.0 | 56.1 | 14.0× | 41.1 | 1.96 | **CLIFF >10×**, high_disp, enchant |
| `skill0|sock0|corr1|enc:none|vaal:plain` | 6 | 1.0 | 10.0 | 14.0 | 14.0× | 11.8 | 1.14 | **CLIFF >10×**, high_disp |
| `skill0|sock2|corr1|enc:enchant.stat_4015621042|vaal:plain` | 5 | 50.5 | 70.1 | 1,032.6 | 20.5× | 976.5 | 1.36 | **CLIFF >10×**, high_disp, enchant |

#### +1 Stat Marginal Cost — `#% increased Spell Damage per 10 Spirit` (`explicit.stat_2412053423`, w=0.367, base `[8, 12]`)

| Roll | Regime | n | P20 (ex) | P50 (ex) | ΔP20 / +1 pt | × vs Base Max P20 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 8 | clean | 225 | 1.0 | 1.0 | — | 0.07× |
| 8 | corrupt | 20 | 1.8 | 28.0 | — | 0.13× |
| 9 | clean | 201 | 1.0 | 1.0 | -0.8 | 0.07× |
| 9 | corrupt | 30 | 1.0 | 41.0 | — | 0.07× |
| 10 | clean | 162 | 1.0 | 1.0 | 0.0 | 0.07× |
| 10 | corrupt | 35 | 1.0 | 3.0 | — | 0.07× |
| 11 | clean | 88 | 1.0 | 1.0 | 0.0 | 0.07× |
| 11 | corrupt | 38 | 5.0 | 49.1 | — | 0.35× |
| 12 | clean | 365 | 14.3 | 28.0 | 9.3 | 1.00× |
| 12 | corrupt | 257 | 10.0 | 14.4 | — | 0.70× |
| 13 | corrupt | 37 | 81.3 | 354.4 | 71.3 | 5.69× |
| 14 | corrupt | 85 | 688.4 | 708.8 | 607.1 | 48.13× |
| 15 | corrupt | 23 | 8,123.1 | 11,358.6 | 7,434.7 | 567.89× |

### Liminal Coil

- **Rows:** 552 DB rows → **438 unique `listing_id`s** (114 cross-watchlist dupes).
- **Lifecycle:** active=320, gone=118 (`removed_fast`=0, `removed_slow`=0, `estimated_sold`=143).
- **Filters:** no-buyout=16, unid=0, age>336h=0, socketed>0=35, **3.5×MAD trim:** 27 trimmed (`252.4–699,758.6 ex`), **clean `n`=395**.
- **Currency mix:** `chaos` 266 (60.7%), `divine` 127 (29.0%), `exalted` 43 (9.8%), `chance` 1 (0.2%), `mirror` 1 (0.2%).
- **Clean span (ex):** min `4.0` | P20 `14.0` | P50 `14.0` | P80 `688.4` | max `206,520.0`.

| Bucket (`n >= 5`) | n | P20 (ex) | P50 (ex) | P80 (ex) | P80/P20 | IQR (ex) | MAD_log | Flags |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `skill19|sock0|corr0|enc:none` | 173 | 14.0 | 14.0 | 14.0 | 1.0× | 0.0 | 0.00 | — |
| `skill18|sock0|corr0|enc:none` | 42 | 10.8 | 14.0 | 14.0 | 1.3× | 0.0 | 0.00 | — |
| `skill20|sock0|corr0|enc:none` | 29 | 429.1 | 688.4 | 1,170.3 | 2.7× | 513.8 | 0.60 | — |
| `skill19|sock1|corr1|enc:none|vaal:over` | 22 | 344.2 | 1,204.7 | 5,231.8 | 15.2× | 3,614.1 | 1.84 | **CLIFF >10×**, high_disp, vaal:over |
| `skill19|sock1|corr1|enc:none|vaal:plain` | 14 | 14.0 | 28.0 | 109.4 | 7.8× | 52.6 | 1.03 | high_disp |
| `skill20|sock1|corr1|enc:none|vaal:plain` | 14 | 341.1 | 344.2 | 350.6 | 1.0× | 6.4 | 0.03 | — |
| `skill19|sock1|corr0|enc:none` | 13 | 14.0 | 14.0 | 22.4 | 1.6× | 0.0 | 0.00 | — |
| `skill19|sock1|corr1|enc:none|vaal:mixed` | 12 | 225.9 | 1,032.6 | 2,960.1 | 13.1× | 2,274.3 | 1.63 | **CLIFF >10×**, high_disp |
| `skill19|sock2|corr1|enc:none|vaal:plain` | 12 | 98.2 | 1,548.9 | 41,992.4 | 427.8× | 15,313.7 | 3.50 | **CLIFF >10×**, high_disp |
| `skill20|sock1|corr1|enc:none|vaal:over` | 7 | 1,101.4 | 1,721.0 | 3,442.0 | 3.1× | 2,237.3 | 1.03 | high_disp, vaal:over |
| `skill20|sock1|corr1|enc:none|vaal:bricked` | 5 | 325.3 | 344.2 | 1,101.4 | 3.4× | 696.1 | 0.30 | — |

#### +1 Stat Marginal Cost — `Spell Hits Gain #% of Damage as Extra Chaos Damage per Curse on target` (`explicit.stat_2653175601`, w=0.277, base `[23, 31]`)

| Roll | Regime | n | P20 (ex) | P50 (ex) | ΔP20 / +1 pt | × vs Base Max P20 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 23 | clean | 39 | 14.0 | 14.0 | — | 1.00× |
| 23 | corrupt | 15 | 70.1 | 344.2 | — | 5.00× |
| 24 | clean | 37 | 10.0 | 14.0 | -60.1 | 0.71× |
| 24 | corrupt | 12 | 86.9 | 312.3 | — | 6.20× |
| 25 | clean | 29 | 14.0 | 14.0 | -72.9 | 1.00× |
| 25 | corrupt | 26 | 42.1 | 344.2 | — | 3.00× |
| 26 | clean | 30 | 14.0 | 14.0 | -28.0 | 1.00× |
| 26 | corrupt | 12 | 36.5 | 340.4 | — | 2.60× |
| 27 | clean | 30 | 14.0 | 14.0 | -22.4 | 1.00× |
| 27 | corrupt | 15 | 165.5 | 688.4 | — | 11.80× |
| 28 | clean | 27 | 14.0 | 14.0 | -151.4 | 1.00× |
| 28 | corrupt | 11 | 210.3 | 688.4 | — | 15.00× |
| 29 | clean | 20 | 14.0 | 14.0 | -196.3 | 1.00× |
| 29 | corrupt | 8 | 42.1 | 344.2 | — | 3.00× |
| 30 | clean | 13 | 11.6 | 14.0 | -30.5 | 0.83× |
| 30 | corrupt | 10 | 25.2 | 347.4 | — | 1.80× |
| 31 | clean | 35 | 14.0 | 28.0 | -11.2 | 1.00× |
| 31 | corrupt | 10 | 303.4 | 1,548.9 | — | 21.64× |
| 32 | corrupt | 3 | 1,514.5 | 1,721.0 | 1,211.1 | 108.00× |
| 33 | corrupt | 4 | 2,478.2 | 6,711.9 | 963.8 | 176.73× |
| 34 | corrupt | 5 | 2,478.2 | 3,097.8 | 0.0 | 176.73× |

### Rite of Passage

- **Rows:** 526 DB rows → **526 unique `listing_id`s** (0 cross-watchlist dupes).
- **Lifecycle:** active=522, gone=4 (`removed_fast`=4, `removed_slow`=0, `estimated_sold`=4).
- **Filters:** no-buyout=0, unid=0, age>336h=0, socketed>0=0, **3.5×MAD trim:** 20 trimmed (`102,776.0–699,758.6 ex`), **clean `n`=506**.
- **Currency mix:** `divine` 522 (99.2%), `mirror` 3 (0.6%), `chaos` 1 (0.2%).
- **Clean span (ex):** min `2,271.7` | P20 `56,704.0` | P50 `58,830.4` | P80 `75,724.0` | max `99,818.0`.

| Bucket (`n >= 5`) | n | P20 (ex) | P50 (ex) | P80 (ex) | P80/P20 | IQR (ex) | MAD_log | Flags |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `skill0|sock0|corr0|enc:none` | 500 | 56,653.0 | 58,830.4 | 75,724.0 | 1.3× | 12,047.0 | 0.07 | — |
| `skill0|sock0|corr1|enc:none|vaal:plain` | 6 | 57,481.4 | 58,476.0 | 59,539.2 | 1.0× | 1,543.3 | 0.03 | — |

#### +1 Stat Marginal Cost — `Possessed by Spirit Of The Boar for # seconds on use` (`explicit.stat_1685559578`, w=0.612, base `[10, 20]`)

| Roll | Regime | n | P20 (ex) | P50 (ex) | ΔP20 / +1 pt | × vs Base Max P20 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 12 | clean | 3 | 56,311.1 | 58,169.8 | — | 0.89× |
| 13 | clean | 2 | 57,341.9 | 58,298.8 | 1,030.8 | 0.91× |
| 14 | clean | 4 | 58,563.6 | 59,198.7 | 1,221.6 | 0.92× |
| 15 | clean | 4 | 56,372.4 | 58,686.1 | -2,191.2 | 0.89× |
| 16 | clean | 5 | 58,698.3 | 58,830.4 | 2,325.9 | 0.93× |
| 17 | clean | 4 | 57,802.8 | 59,007.6 | -895.5 | 0.91× |
| 18 | clean | 6 | 58,476.0 | 59,716.4 | 673.2 | 0.92× |
| 19 | clean | 10 | 59,822.7 | 61,095.5 | 1,346.7 | 0.94× |
| 20 | clean | 13 | 63,332.8 | 65,564.0 | 3,510.1 | 1.00× |

#### Mutually-Exclusive Variant Breakdown (Spirit Type)

| Spirit Mod | n | P20 (ex) | P50 (ex) | P80 (ex) | P80/P20 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Possessed by Spirit Of The Stag for # seconds on use | 71 | 88,600.0 | 90,372.0 | 97,408.6 | 1.1× |
| Possessed by Spirit Of The Cat for # seconds on use | 55 | 68,840.0 | 74,691.4 | 77,968.0 | 1.1× |
| Possessed by Spirit Of The Primate for # seconds on use | 23 | 64,296.6 | 68,495.8 | 79,740.0 | 1.2× |
| Possessed by Spirit Of The Boar for # seconds on use | 53 | 58,476.0 | 59,893.6 | 63,332.8 | 1.1× |
| Possessed by Spirit Of The Owl for # seconds on use | 62 | 56,793.0 | 58,121.6 | 60,245.4 | 1.1× |
| Possessed by Spirit Of The Wolf for # seconds on use | 58 | 56,448.8 | 57,412.8 | 58,514.0 | 1.0× |
| Possessed by Spirit Of The Ox for # seconds on use | 54 | 56,104.6 | 58,514.0 | 60,518.2 | 1.1× |
| Possessed by Spirit Of The Bear for # seconds on use | 49 | 55,622.7 | 56,793.0 | 58,491.2 | 1.1× |
| Possessed by Spirit Of The Serpent for # seconds on use | 81 | 55,072.0 | 56,793.0 | 58,476.0 | 1.1× |

---

## Study 2 — Residual, Calibration & Age/Survivorship Audit

### Threaded Light (`n=1567`, `use_gbdt=True`)

- **Prod CV (tempdir):** pinball(q20)=`0.2335` | skill=`+0.336` | MdAPE(cal)=`36.2%` | P20 cov=`20.0%` | `oof_sigma`=`0.318` | `cqr_z`=`+0.005` | `cal_shift_log`=`+0.000`.
- **P50 Median Log Bias:** `+0.000` (+0.0%).
- **Age/Survivorship (`median_age=9.3h`, half-life `48.0h`):**
  - vs `log(p) - pred_p50`: Spearman `r=-0.055` (`p=2.93e-02`), OLS slope=`-0.014` (`R²=0.000`, `p=6.15e-01`).
  - vs `log(p) - base_p50`: Spearman `r=-0.116`, OLS slope=`-0.181` (`R²=0.012`).

| Bucket (`n >= 5`) | n | P20 Cov (cal, tgt 20%) | P50 Log Bias | Bucket σ |
| --- | ---: | ---: | ---: | ---: |
| `skill0|sock0|corr0|enc:none` | 901 | 22.3% | +0.000 | 0.030 |
| `skill0|sock1|corr0|enc:none` | 108 | 18.6% | -0.011 | 0.279 |
| `skill0|sock2|corr1|enc:none|vaal:plain` | 97 | 20.3% | +0.142 | 0.978 |
| `skill0|sock1|corr1|enc:none|vaal:mixed` | 80 | 19.7% | -0.049 | 0.645 |
| `skill0|sock1|corr1|enc:none|vaal:over` | 65 | 16.0% | -0.207 | 0.580 |
| `skill0|sock1|corr1|enc:none|vaal:plain` | 64 | 11.9% | -0.206 | 1.002 |
| `skill0|sock1|corr1|enc:enchant.stat_2974417149|vaal:plain` | 43 | 11.3% | +0.052 | 1.539 |
| `skill0|sock2|corr0|enc:none` | 32 | 20.5% | -0.041 | 0.479 |
| `skill0|sock1|corr1|enc:enchant.stat_4015621042|vaal:plain` | 20 | 22.4% | +0.036 | 0.705 |
| `skill0|sock3|corr1|enc:none|vaal:plain` | 20 | 13.6% | +0.009 | 0.632 |
| `skill0|sock1|corr1|enc:enchant.stat_1050105434|vaal:plain` | 20 | 26.4% | -0.411 | 1.066 |
| `skill0|sock0|corr1|enc:none|vaal:over` | 16 | 15.8% | +0.451 | 1.329 |
| `skill0|sock0|corr1|enc:none|vaal:mixed` | 13 | 20.6% | +0.134 | 1.302 |
| `skill0|sock2|corr1|enc:none|vaal:mixed` | 10 | 0.0% | -0.317 | 1.450 |
| `skill0|sock1|corr1|enc:none|vaal:bricked` | 9 | 18.8% | -0.006 | 1.173 |
| `skill0|sock2|corr1|enc:enchant.stat_1050105434|vaal:plain` | 7 | 28.6% | +0.139 | 1.743 |
| `skill0|sock2|corr1|enc:enchant.stat_2974417149|vaal:plain` | 6 | 17.0% | +0.127 | 1.588 |
| `skill0|sock0|corr1|enc:enchant.stat_2974417149|vaal:plain` | 6 | 0.0% | +0.585 | 0.648 |
| `skill0|sock0|corr1|enc:enchant.stat_4015621042|vaal:plain` | 6 | 15.7% | +1.425 | 2.665 |
| `skill0|sock0|corr1|enc:enchant.stat_1050105434|vaal:plain` | 6 | 20.4% | +0.692 | 1.715 |
| `skill0|sock0|corr1|enc:none|vaal:plain` | 6 | 6.4% | -1.206 | 1.370 |
| `skill0|sock2|corr1|enc:enchant.stat_4015621042|vaal:plain` | 5 | 0.0% | -1.112 | 1.642 |

### Liminal Coil (`n=395`, `use_gbdt=True`)

- **Prod CV (tempdir):** pinball(q20)=`0.3236` | skill=`-0.008` | MdAPE(cal)=`60.0%` | P20 cov=`19.9%` | `oof_sigma`=`0.716` | `cqr_z`=`+0.028` | `cal_shift_log`=`+0.022`.
- **P50 Median Log Bias:** `+0.000` (+0.0%).
- **Age/Survivorship (`median_age=32.1h`, half-life `48.0h`):**
  - vs `log(p) - pred_p50`: Spearman `r=-0.001` (`p=9.86e-01`), OLS slope=`-0.040` (`R²=0.001`, `p=5.35e-01`).
  - vs `log(p) - base_p50`: Spearman `r=-0.010`, OLS slope=`-0.140` (`R²=0.009`).

| Bucket (`n >= 5`) | n | P20 Cov (cal, tgt 20%) | P50 Log Bias | Bucket σ |
| --- | ---: | ---: | ---: | ---: |
| `skill19|sock0|corr0|enc:none` | 173 | 15.5% | +0.000 | 0.218 |
| `skill18|sock0|corr0|enc:none` | 42 | 10.9% | +0.008 | 0.381 |
| `skill20|sock0|corr0|enc:none` | 29 | 16.1% | -0.045 | 0.640 |
| `skill19|sock1|corr1|enc:none|vaal:over` | 22 | 46.0% | -0.472 | 1.929 |
| `skill19|sock1|corr1|enc:none|vaal:plain` | 14 | 21.2% | -0.087 | 1.467 |
| `skill20|sock1|corr1|enc:none|vaal:plain` | 14 | 45.0% | +0.247 | 0.786 |
| `skill19|sock1|corr0|enc:none` | 13 | 25.6% | +0.132 | 0.903 |
| `skill19|sock1|corr1|enc:none|vaal:mixed` | 12 | 20.3% | -0.278 | 1.564 |
| `skill19|sock2|corr1|enc:none|vaal:plain` | 12 | 20.4% | -0.283 | 1.470 |
| `skill20|sock1|corr1|enc:none|vaal:over` | 7 | 25.3% | -0.152 | 0.957 |
| `skill20|sock1|corr1|enc:none|vaal:bricked` | 5 | 27.7% | -0.277 | 1.117 |

### Rite of Passage (`n=506`, `use_gbdt=True`)

- **Prod CV (tempdir):** pinball(q20)=`0.0250` | skill=`+0.367` | MdAPE(cal)=`3.3%` | P20 cov=`20.0%` | `oof_sigma`=`0.041` | `cqr_z`=`-0.019` | `cal_shift_log`=`-0.001`.
- **P50 Median Log Bias:** `+0.001` (+0.1%).
- **Age/Survivorship (`median_age=6.8h`, half-life `48.0h`):**
  - vs `log(p) - pred_p50`: Spearman `r=-0.374` (`p=3.20e-18`), OLS slope=`-0.015` (`R²=0.007`, `p=6.34e-02`).
  - vs `log(p) - base_p50`: Spearman `r=-0.345`, OLS slope=`-0.039` (`R²=0.026`).

| Bucket (`n >= 5`) | n | P20 Cov (cal, tgt 20%) | P50 Log Bias | Bucket σ |
| --- | ---: | ---: | ---: | ---: |
| `skill0|sock0|corr0|enc:none` | 500 | 20.1% | +0.001 | 0.041 |
| `skill0|sock0|corr1|enc:none|vaal:plain` | 6 | 16.6% | +0.026 | 0.044 |

---

## Study 3 — Model Ladder Benchmarks (Identical 5-Fold Stratified Splits)

### Threaded Light (full `n=1567`)

| Sample n | Seeds | Model | Pinball (q20) | Skill vs Hier | MdAPE (P20) | Cov (raw) |
| ---: | ---: | --- | ---: | ---: | ---: | ---: |
| 40 | 2 | Hierarchical Baseline | 0.3971 | +0.000 | 46.2% | 43.2% |
| 40 | 2 | Linear Quantile (α=0.05) | 0.4422 | -0.158 | 83.6% | 32.0% |
| 40 | 2 | Monotonic HGBDT | 0.3819 | +0.030 | 40.4% | 47.5% |
| 80 | 2 | Hierarchical Baseline | 0.4449 | +0.000 | 82.7% | 34.2% |
| 80 | 2 | Linear Quantile (α=0.05) | 0.4255 | +0.046 | 77.3% | 24.6% |
| 80 | 2 | Monotonic HGBDT | 0.5049 | -0.137 | 77.5% | 32.6% |
| 150 | 2 | Hierarchical Baseline | 0.4000 | +0.000 | 81.4% | 40.2% |
| 150 | 2 | Linear Quantile (α=0.05) | 0.3766 | +0.060 | 70.2% | 30.9% |
| 150 | 2 | Monotonic HGBDT | 0.3547 | +0.108 | 61.4% | 30.9% |
| 1567 | 1 | Hierarchical Baseline | 0.3516 | +0.000 | 55.6% | 41.6% |
| 1567 | 1 | Linear Quantile (α=0.05) | 0.3511 | +0.002 | 54.4% | 21.2% |
| 1567 | 1 | Monotonic HGBDT | 0.2335 | +0.336 | 33.3% | 26.9% |

### Liminal Coil (full `n=395`)

| Sample n | Seeds | Model | Pinball (q20) | Skill vs Hier | MdAPE (P20) | Cov (raw) |
| ---: | ---: | --- | ---: | ---: | ---: | ---: |
| 40 | 2 | Hierarchical Baseline | 0.3058 | +0.000 | 46.5% | 40.5% |
| 40 | 2 | Linear Quantile (α=0.05) | 0.3668 | -0.230 | 60.2% | 51.9% |
| 40 | 2 | Monotonic HGBDT | 0.3314 | -0.067 | 52.9% | 29.4% |
| 80 | 2 | Hierarchical Baseline | 0.4000 | +0.000 | 75.5% | 27.7% |
| 80 | 2 | Linear Quantile (α=0.05) | 0.4407 | -0.101 | 75.2% | 29.0% |
| 80 | 2 | Monotonic HGBDT | 0.4486 | -0.122 | 76.7% | 37.4% |
| 150 | 2 | Hierarchical Baseline | 0.3240 | +0.000 | 52.4% | 37.8% |
| 150 | 2 | Linear Quantile (α=0.05) | 0.3154 | +0.028 | 49.9% | 39.7% |
| 150 | 2 | Monotonic HGBDT | 0.3412 | -0.051 | 58.7% | 32.2% |
| 395 | 1 | Hierarchical Baseline | 0.3210 | +0.000 | 51.0% | 44.6% |
| 395 | 1 | Linear Quantile (α=0.05) | 0.3288 | -0.024 | 50.4% | 40.2% |
| 395 | 1 | Monotonic HGBDT | 0.3236 | -0.008 | 56.4% | 24.6% |

### Rite of Passage (full `n=506`)

| Sample n | Seeds | Model | Pinball (q20) | Skill vs Hier | MdAPE (P20) | Cov (raw) |
| ---: | ---: | --- | ---: | ---: | ---: | ---: |
| 40 | 2 | Hierarchical Baseline | 0.0320 | +0.000 | 5.4% | 21.0% |
| 40 | 2 | Linear Quantile (α=0.05) | 0.0340 | -0.051 | 5.2% | 24.4% |
| 40 | 2 | Monotonic HGBDT | 0.0266 | +0.148 | 5.0% | 27.2% |
| 80 | 2 | Hierarchical Baseline | 0.0321 | +0.000 | 4.8% | 21.7% |
| 80 | 2 | Linear Quantile (α=0.05) | 0.0316 | +0.016 | 3.8% | 25.2% |
| 80 | 2 | Monotonic HGBDT | 0.0181 | +0.439 | 3.4% | 26.9% |
| 150 | 2 | Hierarchical Baseline | 0.0305 | +0.000 | 4.1% | 23.9% |
| 150 | 2 | Linear Quantile (α=0.05) | 0.0294 | +0.035 | 4.0% | 18.9% |
| 150 | 2 | Monotonic HGBDT | 0.0197 | +0.353 | 3.9% | 22.6% |
| 506 | 1 | Hierarchical Baseline | 0.0395 | +0.000 | 4.6% | 20.4% |
| 506 | 1 | Linear Quantile (α=0.05) | 0.0382 | +0.031 | 4.0% | 19.7% |
| 506 | 1 | Monotonic HGBDT | 0.0250 | +0.367 | 3.1% | 22.3% |

---

## Study 4 — Feature & Weight Ablation Study

### Threaded Light

| Variant | Pinball (q20) | Δ Pinball | Skill | MdAPE | Δ MdAPE |
| --- | ---: | ---: | ---: | ---: | ---: |
| **Full feature set (gross)** | 0.2335 | — | +0.336 | 33.3% | — |
| Drop `log1p(age_hours)` | 0.2452 | +0.0117 | +0.303 | 43.0% | +9.7 pp |
| Drop `corrupted_over/under_rolls` | 0.2379 | +0.0044 | +0.324 | 36.7% | +3.4 pp |
| Drop `empty_socket` & `socketed_value` | 0.2396 | +0.0061 | +0.319 | 36.5% | +3.2 pp |
| Target = `net_price_exalt` (full; `122` socketed) | 0.2396 | +0.0061 | +0.327 | 34.0% | +0.7 pp |
| Socketed subset (`n=122`, `gross-0.8*rune<=1ex`: `24`) | 0.3296 (net) | +0.0609 vs 0.2687 (gross) | — | — | — |

### Liminal Coil

| Variant | Pinball (q20) | Δ Pinball | Skill | MdAPE | Δ MdAPE |
| --- | ---: | ---: | ---: | ---: | ---: |
| **Full feature set (gross)** | 0.3236 | — | -0.008 | 56.4% | — |
| Drop `log1p(age_hours)` | 0.3165 | -0.0070 | +0.014 | 52.1% | -4.3 pp |
| Drop `corrupted_over/under_rolls` | 0.3272 | +0.0037 | -0.019 | 60.3% | +4.0 pp |
| Drop `empty_socket` & `socketed_value` | 0.3238 | +0.0002 | -0.009 | 58.1% | +1.7 pp |
| Target = `net_price_exalt` (full; `29` socketed) | 0.3178 | -0.0058 | +0.010 | 54.6% | -1.8 pp |
| Socketed subset (`n=29`, `gross-0.8*rune<=1ex`: `2`) | 0.4542 (net) | -0.0312 vs 0.4853 (gross) | — | — | — |

### Rite of Passage

| Variant | Pinball (q20) | Δ Pinball | Skill | MdAPE | Δ MdAPE |
| --- | ---: | ---: | ---: | ---: | ---: |
| **Full feature set (gross)** | 0.0250 | — | +0.367 | 3.1% | — |
| Drop `log1p(age_hours)` | 0.0253 | +0.0003 | +0.359 | 3.2% | +0.1 pp |

---

## Executive Summary & Prioritized Recommendations

| Priority | Finding (Backed by Live Data) | Recommended Action |
| :---: | --- | --- |
| **P0** | **`log1p(age_hours)` has `monotonic_cst=+1`, yet age vs residual Spearman `r` is negative across all 3 items** (`Threaded Light` `r=-0.055`, `Liminal Coil` `r=-0.001`, **`Rite of Passage` `r=-0.374, p=3.20e-18`**). Ablation is mixed: dropping it **improves `Liminal Coil`** (`-0.0070` pinball, `-4.3 pp` MdAPE, flipping skill `-0.008 → +0.014`) while **hurting `Threaded Light`** (`+0.0117` pinball, `+9.7 pp` MdAPE) where older listings act as a stale-price proxy. | Remove the hard `+1` monotonicity constraint on `log1p(age_hours)` (allow `0` unconstrained) rather than dropping the feature outright, and re-verify on chronological forward splits in Phase 2. |
| **P0** | **Current `use_gbdt` fallback gate (`skill >= -0.05`) keeps a worse model on `Liminal Coil` (`skill=-0.008`, MdAPE `56.4%` raw / `60.0%` cal vs `51.0%` baseline).** `Linear Quantile` does NOT beat `Hier`/`GBDT` cleanly across `n=40–150` because cliff items (`Threaded Light`, `Rite of Passage`) are strongly nonlinear. | Do **not** hard-code a blanket `linear_quantile` tier for `20 <= n < 120`. Instead tighten CV-gated model selection to `{hier, linear_quantile, gbdt}` requiring `skill >= +0.02` over `Hierarchical Baseline` before promoting GBDT/Linear. |
| **P1** | **Unmodeled hidden cliffs cause huge within-bucket dispersion (`P80/P20` up to `427.8×` on `Liminal Coil` `sock2|corr1|plain`, `28×` on `Threaded Light` `sock0|corr0`, `567.89×` jump on `Threaded Light` `12→15` Spell Dmg/Spirit, `176.73×` on `Liminal Coil` `31→34` Extra Chaos).** `Rite of Passage` mixes 9 mutually-exclusive Spirit types (`55.1k–88.6k ex` P20) in one bucket. | Promote PoE2 Vaal `implicitMods`, `sanctified`/`twice_corrupted`/`mutated`, and mutually-exclusive variant keys (e.g., `Rite of Passage` Spirit type) into bucket/hierarchy keys; enable Focus Stat mode for cliff uniques like `Threaded Light`. |
| **P1** | **Global CQR hits `19.9–20.0%` coverage, but sparse/corrupted buckets miscalibrate badly** (e.g. `Threaded Light` `sock2|corr1|mixed` `0.0%`, `Liminal Coil` `skill19|sock1|corr1|vaal:over` `46.0%`, bias `-0.472`; `skill20|sock1|corr1|vaal:plain` `45.0%`). | Add shrunk per-bucket conformal shifts (`cqr_z_bucket` shrunk toward global `cqr_z`) rather than a single global `cqr_z` multiplier. |
| **P1** | **`3.5×MAD` upper-fence trims legitimate high-roll buckets while rare buckets pass `170k ex`**, because `b_cut` fires when `n >= 10` (`MAD_log=0.00–0.06` floored to `0.15` trims `158 ex` clean/common rows) while `n < 10` uses global cutoff. | Guard `b_cut` against zero-MAD compression when a bucket has discrete price cliffs (e.g. compare against top-roll sub-group or skip trimming when `MAD_log < 0.05` and explicit mod value is at max/over-roll). |
| **P1** | **`empty_socket_count` & `socketed_value_exalt` consistently help** (`Threaded Light` `+0.0061` pinball when dropped; `Liminal Coil` `+0.0002` pinball / `+1.7 pp` MdAPE). **`corrupted_over/under_rolls` also help both** (`+0.0044` / `+0.0037` pinball when dropped). **Net-of-rune target dramatically helps `Liminal Coil` (`-0.0058` full, `-0.0312` socketed)** but **hurts `Threaded Light` (`+0.0061` full, `+0.0609` socketed)** because `24/122` socketed rows hit `gross - 0.8*rune <= 1 ex`. | Keep `empty_socket_count`, `socketed_value_exalt`, and `corrupted_over/under_rolls` enabled. Only switch `use_net_rune_price` on when `median_price_exalt` is well above rune prices (or floor `net_price_exalt` / model net-additive in Exalt space for cheap bases). |
| **P2** | **Cross-watchlist duplicates inflate raw counts** (`Liminal Coil`: `114` dupes / `20.7%`; `Threaded Light`: `8` dupes). | Keep `listing_id` deduplication mandatory in all analytics, pooling, and snapshot metrics (already done in `ListingsRepoMixin.get_pool_training_listings`). |
