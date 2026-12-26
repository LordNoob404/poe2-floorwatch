#!/usr/bin/env Rscript
# Study 3: Survival Analysis & Clearing-Time Probability (survival, flexsurv, icenReg, cmprsk).
# Works immediately on active vs. removed_fast/removed_slow data AND automatically enables
# interval-censored [tts_lower_hours, tts_upper_hours] + competing-risks (sold vs. repriced)
# once Verify Sold accumulates >= 15 verified transitions.

suppressPackageStartupMessages({
  library(dplyr)
  library(tidyr)
  library(ggplot2)
  library(survival)
  library(flexsurv)
  library(icenReg)
  library(cmprsk)
})

resolve_paths <- function() {
  if (file.exists("studies/snapshots/latest/listings.csv")) {
    list(snap = "studies/snapshots/latest", out = "studies/r/output")
  } else {
    list(snap = "../snapshots/latest", out = "output")
  }
}

main <- function() {
  paths <- resolve_paths()
  dir.create(paths$out, recursive = TRUE, showWarnings = FALSE)
  df <- read.csv(file.path(paths$snap, "listings.csv"), stringsAsFactors = FALSE)

  # Compute per-bucket empirical P20 floor so discount ratio is comparable across all 4 items.
  bkt_p20 <- df %>%
    filter(identified == 1, is.finite(price_exalt), price_exalt > 0) %>%
    group_by(item_group, bucket_key) %>%
    summarise(b_n = n(), b_p20 = quantile(price_exalt, 0.20), .groups = "drop")

  g_p20 <- df %>%
    filter(identified == 1, is.finite(price_exalt), price_exalt > 0) %>%
    group_by(item_group) %>%
    summarise(g_p20 = quantile(price_exalt, 0.20), .groups = "drop")

  surv_df <- df %>%
    filter(identified == 1, is.finite(price_exalt), price_exalt > 0) %>%
    mutate(
      dur_h = suppressWarnings(as.numeric(observed_duration_hours)),
      fee_g = suppressWarnings(as.numeric(fee_gold)),
      tts_lo = suppressWarnings(as.numeric(tts_lower_hours)),
      tts_hi = suppressWarnings(as.numeric(tts_upper_hours))
    ) %>%
    filter(is.finite(dur_h), dur_h > 0, dur_h <= 336) %>%
    left_join(bkt_p20, by = c("item_group", "bucket_key")) %>%
    left_join(g_p20, by = "item_group") %>%
    mutate(
      ref_p20 = ifelse(!is.na(b_n) & b_n >= 5L, b_p20, g_p20),
      price_ratio = price_exalt / pmax(ref_p20, 1e-6),
      log_ratio = pmin(4.0, pmax(-3.0, log(price_ratio))),
      log_fee = log1p(ifelse(is.finite(fee_g) & fee_g > 0, fee_g, 0)),
      # Primary event: fast removal or verified gone (1); active & slow removals censored (0).
      ev_fast = as.integer(lifecycle_status %in% c("gone_verified", "removed_fast")),
      ev_any  = as.integer(lifecycle_status %in% c("gone_verified", "removed_fast", "removed_slow")),
      price_band = factor(
        case_when(
          price_ratio < 0.85 ~ "<0.85x P20 (Underpriced)",
          price_ratio <= 1.05 ~ "0.85-1.05x P20 (At Floor)",
          price_ratio <= 1.50 ~ "1.05-1.50x P20 (Mid)",
          TRUE ~ ">1.50x P20 (Overpriced)"
        ),
        levels = c("<0.85x P20 (Underpriced)", "0.85-1.05x P20 (At Floor)", "1.05-1.50x P20 (Mid)", ">1.50x P20 (Overpriced)")
      )
    )

  cat("=== STUDY 3: SURVIVAL COHORT SUMMARY ===\n")
  print(table(surv_df$item_name, surv_df$lifecycle_status))

  if (sum(surv_df$ev_fast) < 10L) {
    cat("Insufficient clearing events (<10) for survival modeling.\n")
    return(invisible(NULL))
  }

  # 1. Kaplan-Meier curves by price-to-P20 band
  km_fit <- survfit(Surv(dur_h, ev_fast) ~ price_band, data = surv_df)
  lr <- survdiff(Surv(dur_h, ev_fast) ~ price_band, data = surv_df)
  lr_p <- 1 - pchisq(lr$chisq, df = length(lr$n) - 1L)
  cat(sprintf("\nLog-rank test across price bands: chi2 = %.2f, p = %.3e\n", lr$chisq, lr_p))

  km_rows <- list()
  for (i in seq_along(km_fit$strata)) {
    nm <- sub("^price_band=", "", names(km_fit$strata)[i])
    st <- if (i == 1L) 1L else sum(km_fit$strata[seq_len(i - 1L)]) + 1L
    en <- sum(km_fit$strata[seq_len(i)])
    km_rows[[i]] <- tibble(
      price_band = factor(nm, levels = levels(surv_df$price_band)),
      time_h = c(0, km_fit$time[st:en]),
      clear_prob = c(0, 1 - km_fit$surv[st:en])
    )
  }
  km_plot_df <- bind_rows(km_rows) %>% filter(time_h <= 72)

  p_km <- ggplot(km_plot_df, aes(x = time_h, y = clear_prob, color = price_band)) +
    geom_step(linewidth = 1.05) +
    scale_y_continuous(labels = function(x) paste0(round(x * 100), "%"), limits = c(0, 1)) +
    scale_color_manual(values = c("#22c55e", "#38bdf8", "#f59e0b", "#ef4444"), name = "Price vs. Bucket P20") +
    labs(
      title = "Empirical Clearing Probability Over First 72h (Kaplan-Meier)",
      subtitle = sprintf("Log-rank p = %.2e | n = %d listings (%d fast-clearing events)", lr_p, nrow(surv_df), sum(surv_df$ev_fast)),
      x = "Hours Since Listing Indexed",
      y = "Cumulative Clearing Probability"
    ) +
    theme_minimal(base_size = 11)
  ggsave(file.path(paths$out, "03_km_survival_by_discount.png"), p_km, width = 9, height = 5.2, dpi = 150)

  # 2. Parametric AFT model stratified to pools that actually have disappearance tracking (>=10 fast events)
  monitored_groups <- surv_df %>%
    group_by(item_group) %>%
    summarise(ev_cnt = sum(ev_fast), .groups = "drop") %>%
    filter(ev_cnt >= 10L) %>%
    pull(item_group)
  aft_df <- surv_df %>%
    filter(item_group %in% monitored_groups) %>%
    mutate(pool_f = factor(item_group))

  aft_fml <- if (nlevels(aft_df$pool_f) > 1L) {
    Surv(dur_h, ev_fast) ~ log_ratio + log_fee + corrupted + pool_f
  } else {
    Surv(dur_h, ev_fast) ~ log_ratio + log_fee + corrupted
  }
  aft_w <- tryCatch(flexsurvreg(aft_fml, data = aft_df, dist = "weibull"), error = function(e) NULL)
  aft_ll <- tryCatch(flexsurvreg(aft_fml, data = aft_df, dist = "llogis"), error = function(e) NULL)

  best_aft <- if (!is.null(aft_ll) && (is.null(aft_w) || aft_ll$AIC < aft_w$AIC)) aft_ll else aft_w
  best_name <- if (!is.null(aft_ll) && identical(best_aft, aft_ll)) "log-logistic" else "weibull"
  cat(sprintf("Monitored pools (%d): %s | n = %d (%d fast events)\n",
              length(monitored_groups), paste(monitored_groups, collapse = ", "), nrow(aft_df), sum(aft_df$ev_fast)))
  cat(sprintf("AFT AIC — Weibull: %.1f | Log-Logistic: %.1f (winner: %s)\n",
              if (!is.null(aft_w)) aft_w$AIC else NA,
              if (!is.null(aft_ll)) aft_ll$AIC else NA, best_name))

  if (!is.null(best_aft)) {
    print(best_aft$res)
    med_fee <- median(aft_df$log_fee[aft_df$log_fee > 0], na.rm = TRUE)
    if (!is.finite(med_fee)) med_fee <- 0
    ref_pool <- names(sort(table(aft_df$pool_f), decreasing = TRUE))[1]
    grid <- tibble(
      discount_label = c("-45% (T3)", "-30% (T2)", "-20% (T1)", "At P20 (0%)", "+30% Above", "+100% Above"),
      price_ratio = c(0.55, 0.70, 0.80, 1.00, 1.30, 2.00),
      log_ratio = log(c(0.55, 0.70, 0.80, 1.00, 1.30, 2.00)),
      log_fee = med_fee,
      corrupted = 0L,
      pool_f = factor(ref_pool, levels = levels(aft_df$pool_f))
    )
    preds <- summary(best_aft, newdata = grid, t = c(2, 6, 24), tidy = TRUE)
    preds$discount_label <- rep(grid$discount_label, each = 3L)
    out_tbl <- preds %>%
      mutate(clear_prob = round(1 - est, 3), horizon = paste0("p_clear_", time, "h")) %>%
      select(discount_label, horizon, clear_prob) %>%
      pivot_wider(names_from = horizon, values_from = clear_prob) %>%
      mutate(aft_family = best_name, ref_pool = ref_pool)
    write.csv(out_tbl, file.path(paths$out, "03_clearing_probabilities.csv"), row.names = FALSE)
    cat("\n=== PREDICTED CLEARING PROBABILITIES (MONITORED POOLS, MEDIAN FEE, CLEAN) ===\n")
    print(out_tbl)
  }

  # 3. Automatic interval-censored & competing-risks hooks once Verify Sold data grows
  n_iv <- sum(is.finite(surv_df$tts_lo) & is.finite(surv_df$tts_hi) & surv_df$tts_hi > surv_df$tts_lo)
  n_rep <- sum(surv_df$lifecycle_status == "repriced")
  cat(sprintf("\nInterval-censored rows available: %d (activates icenReg at >=15)\n", n_iv))
  cat(sprintf("Repriced competing-risk rows available: %d (activates cmprsk at >=15)\n", n_rep))

  if (n_iv >= 15L) {
    iv_df <- surv_df %>%
      mutate(L = ifelse(ev_fast == 1L & is.finite(tts_lo), pmax(0.01, tts_lo), ifelse(ev_fast == 1L, 0.01, dur_h)),
             R = ifelse(ev_fast == 1L & is.finite(tts_hi), pmax(L + 0.01, tts_hi), Inf))
    ic_fit <- tryCatch(ic_par(cbind(L, R) ~ log_ratio + log_fee + corrupted, data = iv_df, dist = "weibull"), error = function(e) NULL)
    if (!is.null(ic_fit)) {
      cat("\n=== INTERVAL-CENSORED WEIBULL AFT (icenReg) ===\n")
      print(summary(ic_fit))
    }
  }
  if (n_rep >= 15L) {
    ci <- tryCatch(cuminc(surv_df$dur_h, ifelse(surv_df$lifecycle_status == "repriced", 2L, surv_df$ev_fast)), error = function(e) NULL)
    if (!is.null(ci)) cat("Competing-risks cuminc computed successfully.\n")
  }
}

main()
