#!/usr/bin/env Rscript
# Study 1: Smooth Quantile GAMs (qgam), Linear Quantile Regression (quantreg::rq),
# and Generalized Random Forests (grf::quantile_forest) on PoE2 FloorWatch pools.
# Specifically evaluates Vaal over-roll corruption curves & small-n (20..120) quantile models.

suppressPackageStartupMessages({
  library(dplyr)
  library(tidyr)
  library(ggplot2)
  library(quantreg)
  library(qgam)
  library(grf)
})

resolve_paths <- function() {
  if (file.exists("studies/snapshots/latest/listings.csv")) {
    list(snap = "studies/snapshots/latest", out = "studies/r/output")
  } else {
    list(snap = "../snapshots/latest", out = "output")
  }
}

pinball_loss <- function(y_true, y_pred, q = 0.20) {
  u <- y_true - y_pred
  mean(pmax(q * u, (q - 1) * u), na.rm = TRUE)
}

mdape_exp <- function(y_true, y_pred) {
  p_true <- exp(y_true)
  p_pred <- exp(y_pred)
  median(abs(p_pred - p_true) / p_true, na.rm = TRUE)
}

make_strat_folds <- function(strata, k = 5L, seed = 42L) {
  set.seed(seed)
  n <- length(strata)
  folds <- integer(n)
  by_s <- split(seq_len(n), as.character(strata))
  for (idx in by_s) {
    shuf <- sample(idx)
    folds[shuf] <- ((seq_along(shuf) - 1L) %% k) + 1L
  }
  folds
}

trim_trolls_95 <- function(df) {
  df %>%
    group_by(bucket_key) %>%
    mutate(b_n = n(), b_q95 = quantile(price_exalt, 0.95, na.rm = TRUE)) %>%
    ungroup() %>%
    mutate(g_q95 = quantile(price_exalt, 0.95, na.rm = TRUE),
           cap = ifelse(b_n >= 20, b_q95, g_q95)) %>%
    filter(price_exalt <= cap) %>%
    select(-b_n, -b_q95, -g_q95, -cap)
}

eval_pool_models <- function(df_pool, pool_name) {
  df_pool <- df_pool %>%
    filter(identified == 1, is.finite(log_price), is.finite(age_hours), age_hours <= 336) %>%
    trim_trolls_95()

  n <- nrow(df_pool)
  if (n < 30L) return(NULL)

  # Collapse rare buckets (< 5 rows) into "other" for factor stability in rq/qgam.
  bkt_cnt <- table(df_pool$bucket_key)
  keep_bkts <- names(bkt_cnt[bkt_cnt >= 5L])
  df_pool <- df_pool %>%
    mutate(
      bkt_f = factor(ifelse(bucket_key %in% keep_bkts, bucket_key, "__other__")),
      log_age = log1p(pmax(0, age_hours)),
      r1 = suppressWarnings(as.numeric(roll_1_val)),
      r2 = suppressWarnings(as.numeric(roll_2_val))
    )
  has_r1 <- sum(is.finite(df_pool$r1)) >= 0.7 * n && length(unique(na.omit(df_pool$r1))) >= 4
  has_r2 <- sum(is.finite(df_pool$r2)) >= 0.7 * n && length(unique(na.omit(df_pool$r2))) >= 4
  if (has_r1) df_pool$r1[!is.finite(df_pool$r1)] <- median(df_pool$r1, na.rm = TRUE)
  if (has_r2) df_pool$r2[!is.finite(df_pool$r2)] <- median(df_pool$r2, na.rm = TRUE)

  folds <- make_strat_folds(df_pool$bkt_f, k = 5L, seed = 42L)
  pred_base <- rep(NA_real_, n)
  pred_rq   <- rep(NA_real_, n)
  pred_qgam <- rep(NA_real_, n)
  pred_grf  <- rep(NA_real_, n)

  for (k in 1:5) {
    tr <- df_pool[folds != k, , drop = FALSE]
    va <- df_pool[folds == k, , drop = FALSE]
    # Align unseen factor levels to "__other__" or most common training level.
    tr_lvls <- unique(as.character(tr$bkt_f))
    fallback_lvl <- names(sort(table(tr$bkt_f), decreasing = TRUE))[1]
    va$bkt_f <- factor(ifelse(as.character(va$bkt_f) %in% tr_lvls, as.character(va$bkt_f), fallback_lvl), levels = tr_lvls)
    tr$bkt_f <- factor(as.character(tr$bkt_f), levels = tr_lvls)

    # 1. Bucket P20 baseline
    g20 <- as.numeric(quantile(tr$log_price, 0.20))
    b20_map <- tr %>% group_by(bkt_f) %>% summarise(q20 = quantile(log_price, 0.20), .groups = "drop")
    pred_base[folds == k] <- ifelse(
      as.character(va$bkt_f) %in% as.character(b20_map$bkt_f),
      b20_map$q20[match(as.character(va$bkt_f), as.character(b20_map$bkt_f))],
      g20
    )

    # 2. Linear Quantile Regression (quantreg::rq)
    rhs_terms <- c("log_age", if (length(tr_lvls) > 1L) "bkt_f", if (has_r1) "r1", if (has_r2) "r2")
    fml_lin <- as.formula(paste("log_price ~", paste(rhs_terms, collapse = " + ")))
    fit_rq <- tryCatch(suppressWarnings(rq(fml_lin, tau = 0.20, data = tr)), error = function(e) NULL)
    if (!is.null(fit_rq)) {
      pred_rq[folds == k] <- tryCatch(as.numeric(predict(fit_rq, newdata = va)), error = function(e) pred_base[folds == k])
    } else {
      pred_rq[folds == k] <- pred_base[folds == k]
    }

    # 3. Smooth Quantile GAM (qgam)
    k_r1 <- if (has_r1) min(5L, max(3L, length(unique(tr$r1)) - 1L)) else 0L
    gam_terms <- c(
      "log_age",
      if (length(tr_lvls) > 1L) "bkt_f",
      if (has_r1 && k_r1 >= 3L) sprintf("s(r1, k = %d)", k_r1) else if (has_r1) "r1",
      if (has_r2) "r2"
    )
    fml_gam <- as.formula(paste("log_price ~", paste(gam_terms, collapse = " + ")))
    fit_qgam <- tryCatch(suppressWarnings(qgam(fml_gam, data = tr, qu = 0.20)), error = function(e) NULL)
    if (!is.null(fit_qgam)) {
      pred_qgam[folds == k] <- tryCatch(as.numeric(predict(fit_qgam, newdata = va)), error = function(e) pred_rq[folds == k])
    } else {
      pred_qgam[folds == k] <- pred_rq[folds == k]
    }

    # 4. Generalized Random Forest (grf::quantile_forest)
    X_tr <- model.matrix(fml_lin, data = tr)[, -1, drop = FALSE]
    X_va <- model.matrix(fml_lin, data = va)[, -1, drop = FALSE]
    fit_grf <- tryCatch(
      quantile_forest(X_tr, tr$log_price, quantiles = c(0.20, 0.50), num.trees = 400, seed = 42L),
      error = function(e) NULL
    )
    if (!is.null(fit_grf)) {
      pred_grf[folds == k] <- as.numeric(predict(fit_grf, X_va, quantiles = 0.20)$predictions[, 1])
    } else {
      pred_grf[folds == k] <- pred_base[folds == k]
    }
  }

  y <- df_pool$log_price
  pb_base <- pinball_loss(y, pred_base, 0.20)
  tibble(
    pool = pool_name,
    n = n,
    model = c("bucket_p20", "quantreg_rq", "qgam_spline", "grf_qforest"),
    cv_pinball = c(pb_base, pinball_loss(y, pred_rq), pinball_loss(y, pred_qgam), pinball_loss(y, pred_grf)),
    skill_vs_base = 1 - c(pb_base, pinball_loss(y, pred_rq), pinball_loss(y, pred_qgam), pinball_loss(y, pred_grf)) / pb_base,
    cv_mdape = c(mdape_exp(y, pred_base), mdape_exp(y, pred_rq), mdape_exp(y, pred_qgam), mdape_exp(y, pred_grf)),
    cv_cov = c(mean(y <= pred_base), mean(y <= pred_rq), mean(y <= pred_qgam), mean(y <= pred_grf))
  )
}

fit_threaded_light_curve <- function(listings, mods_long, out_dir) {
  tl_mods <- mods_long %>%
    filter(item_group == "unique:threaded light", stat_hash == "explicit.stat_2412053423") %>%
    select(listing_id, spell_dmg = value, is_over_roll)

  tl <- listings %>%
    filter(item_group == "unique:threaded light", identified == 1, is.finite(log_price), age_hours <= 336) %>%
    inner_join(tl_mods, by = "listing_id") %>%
    filter(is.finite(spell_dmg), spell_dmg >= 8, spell_dmg <= 16) %>%
    mutate(log_age = log1p(pmax(0, age_hours)), sock_f = factor(pmin(socket_count, 3L)))

  if (nrow(tl) < 40L) return(NULL)

  # Empirical per-value P20/P50 + qgam smooth curve (q = 0.20 & 0.50) at age = 0h, sock = 1
  emp <- tl %>%
    group_by(spell_dmg) %>%
    summarise(
      n = n(),
      emp_p20 = quantile(price_exalt, 0.20),
      emp_p50 = quantile(price_exalt, 0.50),
      over_roll = any(is_over_roll == 1),
      .groups = "drop"
    )

  fit20 <- tryCatch(suppressWarnings(qgam(log_price ~ s(spell_dmg, k = 6) + log_age + sock_f, data = tl, qu = 0.20)), error = function(e) NULL)
  fit50 <- tryCatch(suppressWarnings(qgam(log_price ~ s(spell_dmg, k = 6) + log_age + sock_f, data = tl, qu = 0.50)), error = function(e) NULL)

  grid <- tibble(spell_dmg = seq(8, max(tl$spell_dmg), by = 0.5), log_age = 0.0, sock_f = factor("1", levels = levels(tl$sock_f)))
  if (!is.null(fit20) && !is.null(fit50)) {
    p20 <- predict(fit20, newdata = grid, se.fit = TRUE)
    p50 <- predict(fit50, newdata = grid, se.fit = TRUE)
    grid <- grid %>%
      mutate(
        q20_ex = exp(p20$fit),
        q20_lo = exp(p20$fit - 1.96 * p20$se.fit),
        q20_hi = exp(p20$fit + 1.96 * p20$se.fit),
        q50_ex = exp(p50$fit)
      )
  }

  write.csv(emp, file.path(out_dir, "01_threaded_light_step_costs.csv"), row.names = FALSE)

  p <- ggplot(tl, aes(x = spell_dmg, y = price_exalt)) +
    annotate("rect", xmin = 12.2, xmax = max(tl$spell_dmg) + 0.4, ymin = 0.5, ymax = Inf, fill = "#f43f5e", alpha = 0.10) +
    geom_jitter(aes(color = factor(corrupted)), width = 0.15, alpha = 0.35, size = 1.4) +
    scale_y_log10() +
    scale_color_manual(values = c("0" = "#38bdf8", "1" = "#fb7185"), labels = c("Clean", "Corrupted"), name = "State") +
    labs(
      title = "Threaded Light: Spell Damage per 10 Spirit — QGAM Floor & Vaal Over-Roll Cliff",
      subtitle = "Shaded red = Vaal over-roll zone (>12%); ribbon = QGAM q=0.20 95% CI (age=0h, 1-socket)",
      x = "#% increased Spell Damage per 10 Spirit",
      y = "Price (Exalted Orbs, log10 scale)"
    ) +
    theme_minimal(base_size = 11)

  if ("q20_ex" %in% names(grid)) {
    p <- p +
      geom_ribbon(data = grid, aes(x = spell_dmg, ymin = q20_lo, ymax = q20_hi), inherit.aes = FALSE, fill = "#22c55e", alpha = 0.22) +
      geom_line(data = grid, aes(x = spell_dmg, y = q20_ex), inherit.aes = FALSE, color = "#16a34a", linewidth = 1.1) +
      geom_line(data = grid, aes(x = spell_dmg, y = q50_ex), inherit.aes = FALSE, color = "#f59e0b", linetype = "dashed", linewidth = 0.9)
  }
  ggsave(file.path(out_dir, "01_threaded_light_qgam.png"), p, width = 9, height = 5.5, dpi = 150)
  emp
}

main <- function() {
  paths <- resolve_paths()
  dir.create(paths$out, recursive = TRUE, showWarnings = FALSE)
  listings <- read.csv(file.path(paths$snap, "listings.csv"), stringsAsFactors = FALSE)
  mods_long <- read.csv(file.path(paths$snap, "mods_long.csv"), stringsAsFactors = FALSE)

  pools <- listings %>% group_by(item_group, item_name) %>% summarise(n = n(), .groups = "drop") %>% filter(n >= 40) %>% arrange(desc(n))
  res_list <- list()
  for (i in seq_len(nrow(pools))) {
    ig <- pools$item_group[i]
    nm <- pools$item_name[i]
    sub <- listings %>% filter(item_group == ig)
    r <- eval_pool_models(sub, nm)
    if (!is.null(r)) res_list[[length(res_list) + 1L]] <- r
  }
  cv_tbl <- bind_rows(res_list)
  write.csv(cv_tbl, file.path(paths$out, "01_cv_comparison.csv"), row.names = FALSE)
  cat("=== STUDY 1: 5-FOLD STRATIFIED CV (q = 0.20) ===\n")
  print(cv_tbl %>% mutate(across(where(is.numeric), ~ round(.x, 4))), n = 40)

  emp <- fit_threaded_light_curve(listings, mods_long, paths$out)
  if (!is.null(emp)) {
    cat("\n=== THREADED LIGHT SPELL DAMAGE STEP TABLE ===\n")
    print(emp %>% mutate(across(where(is.numeric), ~ round(.x, 2))), n = 20)
  }
}

main()
