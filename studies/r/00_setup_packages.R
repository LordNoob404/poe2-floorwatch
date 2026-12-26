#!/usr/bin/env Rscript
# Idempotent CRAN binary installer for the PoE2 FloorWatch RStudio Statistical Lab.
# Installs ONLY precompiled Windows binaries into the user library (zero Rtools required).

options(repos = c(CRAN = "https://cloud.r-project.org"))

user_lib <- Sys.getenv("R_LIBS_USER")
if (!nzchar(user_lib)) {
  user_lib <- .libPaths()[1]
}
if (!dir.exists(user_lib)) {
  dir.create(user_lib, recursive = TRUE, showWarnings = FALSE)
}
.libPaths(unique(c(user_lib, .libPaths())))

required_pkgs <- c(
  "dplyr",
  "tidyr",
  "ggplot2",
  "quantreg",
  "mgcv",
  "survival",
  "lme4",
  "qgam",
  "glmmTMB",
  "flexsurv",
  "icenReg",
  "cmprsk",
  "grf",
  "jsonlite",
  "plotly",
  "rmarkdown",
  "knitr"
)

installed <- rownames(installed.packages())
missing_pkgs <- setdiff(required_pkgs, installed)

cat("R version:", R.version.string, "\n")
cat("Target library:", user_lib, "\n")

if (length(missing_pkgs) == 0L) {
  cat("All required packages are already installed.\n")
} else {
  cat("Installing missing CRAN binaries:", paste(missing_pkgs, collapse = ", "), "\n")
  install.packages(
    missing_pkgs,
    lib = user_lib,
    type = "binary",
    dependencies = c("Depends", "Imports", "LinkingTo")
  )
}

cat("\nInstalled package versions:\n")
final_installed <- rownames(installed.packages())
for (pkg in required_pkgs) {
  if (pkg %in% final_installed) {
    cat(sprintf("  %-12s %s\n", pkg, as.character(packageVersion(pkg))))
  } else {
    cat(sprintf("  %-12s MISSING\n", pkg))
  }
}
