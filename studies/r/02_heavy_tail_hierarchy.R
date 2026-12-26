#!/usr/bin/env Rscript
# Study 2: Heavy-Tail Student-t Hierarchical Mixed Models (glmmTMB) vs.
# Gaussian Mixed Models (lme4) and Henderson Empirical-Bayes Shrinkage on thin/noisy buckets.

suppressPackageStartupMessages({
  library(dplyr)
  library(tidyr)
  library(ggplot2)
  library(lme4)
  library(glmmTMB)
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

fit_henderson_m <- function(groups, y) {
  g <- as.character(groups)
  tab <- table(g)
  valid_g <- names(tab[tab >= 2L])
  idx <- g %in% valid_g
  if (length(valid_g) < 2L || sum(idx) <= length(valid_g)) return(list(m_hat = 5.0, icc = NA_real_))
  gv <- g[idx]; yv <- y[idx]
  n_tot <- length(yv); k <- length(valid_g)
  ns <- as.numeric(table(gv))
  means <- tapply(yv, gv, mean)
  y_bar <- mean(yv)
  ss_w <- sum(tapply(yv, gv, function(z) sum((z - mean(z))^2)))
  ss_b <- sum(ns * (as.numeric(means) - y_bar)^2)
  ms_w <- ss_w / max(1, n_tot - k)
  ms_b <- ss_b / max(1, k - 1)
  n0 <- (n_tot - sum(ns^2) / n_tot) / max(1, k - 1)
  tau2 <- max(0, (ms_b - ms_w) / max(n0, 1e-6))
  icc <- if ((tau2 + ms_w) > 0) tau2 / (tau2 + ms_w) else 0
  m_hat <- if (tau2 > 1e-6) min(10.0, max(0.3, ms_w / tau2)) else 10.0
  list(m_hat = m_hat, icc = icc, sigma2 = ms_w, tau2 = tau2)
}

eb_bucket_q20 <- function(tr_df, va_df, m_q20) {
  g20 <- as.numeric(quantile(tr_df$log_price, 0.20))
  p_map <- tr_df %>% group_by(parent_bucket_key) %>% summarise(pn = n(), pq20 = quantile(log_price, 0.20), .groups = "drop") %>%
    mutate(pw = pn / (pn + m_q20), p_eb = pw * pq20 + (1 - pw) * g20)
  b_map <- tr_df %>% group_by(bucket_key, parent_bucket_key) %>% summarise(bn = n(), bq20 = quantile(log_price, 0.20), .groups = "drop") %>%
    left_join(p_map %>% select(parent_bucket_key, p_eb), by = "parent_bucket_key") %>%
    mutate(p_eb = ifelse(is.na(p_eb), g20, p_eb), bw = bn / (bn + m_q20), b_eb = bw * bq20 + (1 - bw) * p_eb)

  out <- rep(g20, nrow(va_df))
  m_b <- match(va_df$bucket_key, b_map$bucket_key)
  m_p <- match(va_df$parent_bucket_key, p_map$parent_bucket_key)
  out[!is.na(m_p)] <- p_map$p_eb[m_p[!is.na(m_p)]]
  out[!is.na(m_b)] <- b_map$b_eb[m_b[!is.na(m_b)]]
  out
}

analyze_pool <- function(df, pool_name) {
  # Note: deliberately KEEP un-trimmed raw listings (only age <= 336h) to test heavy-tail Student-t robustness!
  df <- df %>%
    filter(identified == 1, is.finite(log_price), is.finite(age_hours), age_hours <= 336) %>%
    mutate(
      log_age = log1p(pmax(0, age_hours)),
      bkt_f = factor(bucket_key),
      par_f = factor(parent_bucket_key)
    )
  n <- nrow(df)
  if (n < 40L || nlevels(df$bkt_f) < 2L) return(NULL)

  hend <- fit_henderson_m(df$bucket_key, df$log_price)

  # Full-pool fits to inspect Student-t degrees of freedom (df/nu) & AIC vs Gaussian lmer
  fit_gauss <- tryCatch(suppressMessages(suppressWarnings(
    glmmTMB(log_price ~ log_age + (1 | bkt_f), data = df, family = gaussian())
  )), error = function(e) NULL)

  fit_t <- tryCatch(suppressMessages(suppressWarnings(
    glmmTMB(log_price ~ log_age + (1 | bkt_f), data = df, family = t_family())
  )), error = function(e) NULL)

  aic_g <- if (!is.null(fit_gauss)) AIC(fit_gauss) else NA_real_
  aic_t <- if (!is.null(fit_t)) AIC(fit_t) else NA_real_
  nu_t <- if (!is.null(fit_t)) {
    tryCatch(as.numeric(family_params(fit_t)), error = function(e) NA_real_)
  } else NA_real_

  # 5-fold CV comparing Gaussian RE (q20 via normal shift), Student-t RE (q20 via qt), and Henderson EB
  set.seed(42L)
  b_counts <- table(df$bucket_key)
  df$is_thin <- as.integer(b_counts[df$bucket_key] <= 10L)
  folds <- sample(rep(1:5, length.out = n))
  p_hend <- rep(NA_real_, n)
  p_gaus <- rep(NA_real_, n)
  p_stud <- rep(NA_real_, n)

  for (k in 1:5) {
    tr <- df[folds != k, , drop = FALSE]
    va <- df[folds == k, , drop = FALSE]
    h_tr <- fit_henderson_m(tr$bucket_key, tr$log_price)
    m_q20 <- min(8.0, max(1.2, 2.04 * h_tr$m_hat))
    p_hend[folds == k] <- eb_bucket_q20(tr, va, m_q20)

    fg <- tryCatch(suppressWarnings(glmmTMB(log_price ~ log_age + (1 | bkt_f), data = tr, family = gaussian())), error = function(e) NULL)
    if (!is.null(fg)) {
      mu_g <- tryCatch(as.numeric(predict(fg, newdata = va, allow.new.levels = TRUE)), error = function(e) p_hend[folds == k])
      sig_g <- sigma(fg)
      p_gaus[folds == k] <- mu_g + qnorm(0.20) * sig_g
    } else {
      p_gaus[folds == k] <- p_hend[folds == k]
    }

    ft <- tryCatch(suppressWarnings(glmmTMB(log_price ~ log_age + (1 | bkt_f), data = tr, family = t_family())), error = function(e) NULL)
    if (!is.null(ft)) {
      mu_t <- tryCatch(as.numeric(predict(ft, newdata = va, allow.new.levels = TRUE)), error = function(e) p_hend[folds == k])
      sig_t <- sigma(ft)
      df_t <- tryCatch(max(1.5, as.numeric(family_params(ft))), error = function(e) 4.0)
      p_stud[folds == k] <- mu_t + qt(0.20, df = df_t) * sig_t
    } else {
      p_stud[folds == k] <- p_gaus[folds == k]
    }
  }

  y <- df$log_price
  thin_idx <- df$is_thin == 1L
  tibble(
    pool = pool_name,
    n = n,
    n_buckets = nlevels(df$bkt_f),
    n_thin = sum(thin_idx),
    henderson_icc = round(hend$icc, 3),
    henderson_m = round(hend$m_hat, 3),
    student_t_nu = round(nu_t, 2),
    delta_aic_t_vs_gauss = round(aic_t - aic_g, 1),
    pb_all_henderson = round(pinball_loss(y, p_hend), 4),
    pb_all_gaussian  = round(pinball_loss(y, p_gaus), 4),
    pb_all_student_t = round(pinball_loss(y, p_stud), 4),
    pb_thin_henderson = if (sum(thin_idx) >= 5L) round(pinball_loss(y[thin_idx], p_hend[thin_idx]), 4) else NA_real_,
    pb_thin_gaussian  = if (sum(thin_idx) >= 5L) round(pinball_loss(y[thin_idx], p_gaus[thin_idx]), 4) else NA_real_,
    pb_thin_student_t = if (sum(thin_idx) >= 5L) round(pinball_loss(y[thin_idx], p_stud[thin_idx]), 4) else NA_real_
  )
}

main <- function() {
  paths <- resolve_paths()
  dir.create(paths$out, recursive = TRUE, showWarnings = FALSE)
  listings <- read.csv(file.path(paths$snap, "listings.csv"), stringsAsFactors = FALSE)

  pools <- listings %>% group_by(item_group, item_name) %>% summarise(n = n(), .groups = "drop") %>% filter(n >= 40) %>% arrange(desc(n))
  res <- bind_rows(lapply(seq_len(nrow(pools)), function(i) {
    analyze_pool(listings %>% filter(item_group == pools$item_group[i]), pools$item_name[i])
  }))

  write.csv(res, file.path(paths$out, "02_heavy_tail_comparison.csv"), row.names = FALSE)
  cat("=== STUDY 2: HEAVY-TAIL STUDENT-T (glmmTMB) VS GAUSSIAN VS HENDERSON EB ===\n")
  print(res, width = 160)

  plot_df <- res %>%
    select(pool, Henderson_EB = pb_all_henderson, Gaussian_RE = pb_all_gaussian, Student_t_RE = pb_all_student_t) %>%
    pivot_longer(-pool, names_to = "method", values_to = "pinball_q20")

  p <- ggplot(plot_df, aes(x = pool, y = pinball_q20, fill = method)) +
    geom_col(position = position_dodge(width = 0.75), width = 0.65) +
    scale_fill_manual(values = c("Henderson_EB" = "#38bdf8", "Gaussian_RE" = "#f59e0b", "Student_t_RE" = "#22c55e")) +
    labs(
      title = "5-Fold CV Pinball Loss (q=0.20): Student-t vs. Gaussian vs. Henderson EB",
      subtitle = "Lower is better; evaluated on untrimmed listings (age <= 14d) to stress-test heavy-tail troll resistance",
      x = NULL, y = "Pinball Loss (log-price q=0.20)", fill = "Model"
    ) +
    theme_minimal(base_size = 11)
  ggsave(file.path(paths$out, "02_thin_bucket_shrinkage.png"), p, width = 8.5, height = 5, dpi = 150)
}

main()
