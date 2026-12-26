# PoE2 FloorWatch

Passive Firefox MV3 extension paired with a local Python pricing, lifecycle-tracking, and anomaly-detection engine for Path of Exile 2 Instant Buyout trade searches.

## Overview

PoE2 FloorWatch monitors user-selected trade searches across both `pathofexile.com/trade2` and `pathofexile2.com/trade`, normalizes prices across currencies, scores incoming listings against both a structural-bucket Pareto order-book floor and a monotonic dual-quantile regression model (`q=0.20` clearing floor + `q=0.50` fair value), and emits tiered local audio/browser/dashboard (and optional Discord) alerts based on `(Discount %, Absolute Savings, Roll Top %, SNR σ)`.

## Key Guardrails

- **Strictly read-only:** Never clicks buttons, whispers sellers, teleports to hideouts, modifies trade requests, or automates in-game actions.
- **Passive live capture, rate-limit-safe active fetches:** Live search hits are tapped passively via Firefox `webRequest.filterResponseData()`. Active `/fetch/` calls (bootstrap and sold verification) run only through the global shared `RateLimitPacer`, strictly honoring `X-Rate-Limit-*` headers and `Retry-After`.
- **Localhost isolation:** Backend binds strictly to `127.0.0.1:8787`. Extension `host_permissions` are locked to `pathofexile.com`, `pathofexile2.com`, and `127.0.0.1:8787`.
- **Raw price preservation:** Always preserves `price_amount`, `price_currency`, `indexed_at`, and `raw_json` alongside normalized Exalt values.
- **Cross-league FX safety:** Uncached leagues are quarantined instead of borrowing FX rates from another league.

## Features (V2 + P0–P3)

- **Three-tab Dashboard (`Monitor`, `Suggestions`, `Diagnostics`):**
  - **Monitor:** Live Anomaly Feed, FX rates bar, audio/browser alert tester, watchlist & model health cards, expandable Buckets Breakdown table, threshold editor, and What-If simulator.
  - **Suggestions:** Auto-generated watchlist config recommendations with apply/dismiss workflow (`pending`, `applied`, `dismissed`).
  - **Diagnostics:** Health metrics cards, live SSE log stream with Level/Scope filters (backend `/api/logs` also supports `q` text search and `since` time filtering), and JSON log export (plus scrubbed diagnostic bundle at `GET /api/logs/export`).
- **Desired Mods & Fit Gate:** Layer B personal fit score (`player_fit_score`, `desired_roll_top_pct`, `meets_desired_mins`) kept separate from objective P20/P50 market floors. Supports `market_only`, `fit_and_deal`, and `require_desired_mins` alert gates plus opt-in `focus_training_on_desired` (`1.5x` sample weight).
- **Net-of-Rune Valuation:** Computes socketed rune/soul-core market value with a `0.8x` haircut (`socketed_value_exalt`, `net_price_exalt` persisted in SQLite) and an opt-in `use_net_rune_price` toggle per watchlist.
- **Top Price Drivers & `?` Tooltips:** Surfaces Spearman rank-correlation price drivers alongside contextual `?` tooltips explaining Pareto Floor, Model Floor, Effective Floor, Deal Score, SNR (`σ`), Fit Gate, and Net-of-Rune valuation.
- **Verify Sold (`/fetch/`) Lifecycle Tracking & Sales Velocity:** Tracks listing disappearances and active `/fetch/` re-verification (`/verify-candidates`, `/verify-sold`), reporting `Sold 24h`, `Med TTS` (median time-to-sell), and `Clearing` price per structural bucket.
- **Public Market APIs & Static Caching:** Integrates `poe.ninja` unique/rune priors, `poe2scout` OHLC + daily volume, and cached GGG static `data/stats` & `data/filters` metadata (also powering exact stat-template mod parsing).
- **Search Query Decoding:** Automatically decodes gzipped `H4sI...` search query IDs/URLs in the backend (128 KB decompression ceiling) to summarize active price, socket, corruption, iLvl, and stat filters.
- **Multi-domain Support:** Works seamlessly on both `pathofexile.com/trade2` (including `/trade/search/poe2/*`) and `pathofexile2.com/trade`.
- **FX Rates Bar & Auto-Sync:** Displays `Divine`, `Chaos`, `Regal`, `Alch`, and `Exalt` inline, plus a collapsible **All FX** popover with cached rates and volumes. Automatically re-normalizes stored listings on `>=5%` core FX drift and schedules a debounced pool retrain (30-min cooldown) on `>=10%` swing.
- **Item Picker & Import Modals:** Import listings directly via raw fetch JSON, normalized JSON, NDJSON, or CSV (file upload or paste, auto-detected, with optional retrain). Includes Item Picker modal support for quick watchlist setup.
- **Launcher & Data Safety:**
  - `start_floorwatch.ps1` one-click PowerShell launcher (supports `-NoBrowser`).
  - Automatic pre-migration SQLite `.backup()` snapshots in `backend/data/backups/` (keeps last 3).
  - Startup pruning of old `live_events` (30 days), old `model_snapshots` (keeps last 5 per watchlist), and orphan `*.pkl` model artifact garbage collection.

## Architecture

- `backend/` — FastAPI + SQLite (WAL) + `poe.ninja` / `poe2scout` FX & market priors + GGG static cache + gzipped search query decoder + resilient PoE2 trade2 feature extractor + exact discrete DP / Fisher χ² roll percentiles + Pareto dominance floor + hierarchical monotonic dual-quantile `HistGradientBoostingRegressor` + WAV chime/Discord dispatcher + zero-build modular ES dashboard.
- `extension/` — Plain-JS Firefox MV3 extension (`manifest.json`, `ratelimit.js`, `bootstrapper.js`, `background.js`, `content.js`, `popup.html`, `popup.js`, `lib/*.js`).
- `docs/CONTRACTS.md` — Frozen API, SQLite, FX, and enhancement contracts.
- `tests/` — Backend unit tests, E2E acceptance gates, dashboard smoke test, and trade2/FX fixtures.
- `start_floorwatch.ps1` / `sign_extension.ps1` — Local launcher and Firefox extension signing helpers.

## Quick Start

### 1. Backend Setup (Python 3.13 + `uv`)

```powershell
uv venv --python 3.13 backend\.venv
uv pip install --python backend\.venv\Scripts\python.exe -e "backend[dev]"
.\start_floorwatch.ps1
```

You can also start the backend manually without opening a browser:

```powershell
backend\.venv\Scripts\python.exe backend\run.py
```

Open `http://127.0.0.1:8787` for the live dashboard. Optionally set `DISCORD_WEBHOOK_URL` before running to enable non-blocking Discord webhook embeds.

### 2. Firefox Extension

Open `about:debugging#/runtime/this-firefox` → **Load Temporary Add-on** → select `extension\manifest.json`. (Requires Firefox `142.0+` per `browser_specific_settings.gecko.strict_min_version`.)

## Running Tests

```powershell
# Backend unit & E2E acceptance gates
backend\.venv\Scripts\python.exe -m pytest tests -v

# Dashboard HTML/CSS/ESM/API smoke test
backend\.venv\Scripts\python.exe -m pytest tests\e2e\test_dashboard_smoke.py -q

# Extension syntax check
Get-ChildItem extension -Recurse -Filter *.js | ForEach-Object { node --check $_.FullName; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE } }

# Extension unit tests
node --test extension\tests\*.test.mjs
```

## Agentic Debug CLI (Read-Only)

FloorWatch includes a strictly read-only inspection and anomaly-hunting CLI (`mode=ro`, `PRAGMA query_only=ON`, secret-scrubbed) via `.\floorwatch.ps1` (or `backend\cli.py`). See [docs/AGENT_CLI.md](docs/AGENT_CLI.md) for full recipes, exit codes, and agentic debugging playbooks.

```powershell
# One-shot health triage with verdict and recommended next commands
.\floorwatch.ps1 doctor

# System health, DB counts, FX, model snapshots, and watchlists (add --json --compact for agents)
.\floorwatch.ps1 status --json --compact

# Exact feed view (add --live-api to mirror GET /api/events directly)
.\floorwatch.ps1 feed --limit 20 --min-tier 1

# Browse stored listings & parsed mods
.\floorwatch.ps1 listings --item "Threaded Light" --sort price --active-only

# Deep single-listing X-ray (prefix match, raw vs stored vs reparsed audit, dry-run rescore)
.\floorwatch.ps1 inspect 41a69d0f --rescore --json

# Inspect model bundle, bucket baselines vs empirical active pool, and live sweep probes
.\floorwatch.ps1 model "Threaded Light" --probe

# Bulk dry-run rescore diff for recent events against current pool & model
.\floorwatch.ps1 diff "Threaded Light" --limit 15 --only-changed

# Automated anomaly hunter (exit code 2 with --fail-on-high)
.\floorwatch.ps1 anomalies --hours 72 --fail-on-high

# Scrubbed SQLite app_logs query
.\floorwatch.ps1 logs --level error --limit 30
```

## Troubleshooting

- **Backend offline after model switch or session restart:** Restart the local server via `.\start_floorwatch.ps1` (or `backend\.venv\Scripts\python.exe backend\run.py`) and verify `http://127.0.0.1:8787/api/health` returns `{"status":"ok",...}`. Check the **Diagnostics** tab if SSE shows disconnected.
- **Stale or unparsed mods after parser/stat updates:** Click **Re-Train** on the watchlist card (or `POST /api/watchlists/{search_id}/retrain`) to rebuild features and refresh the model snapshot against the cached GGG `data/stats` templates.
- **Firefox AMO signing / temporary add-on loading:** Temporary add-ons loaded via `about:debugging` are cleared on browser restart—reload `extension\manifest.json` after restarting Firefox. For persistent installs, use `.\sign_extension.ps1` to package/sign for AMO (requires Firefox `142.0+` and a matching add-on ID in `extension\manifest.json`).
- **Selector miss warnings in Diagnostics:** If PoE2 updates its trade DOM structure, `content.js` logs selector miss warnings in the **Diagnostics** tab (`live_tap` / `general` scope). Core passive capture via `webRequest.filterResponseData()` continues working even if inline DOM overlays miss a selector.

## License

Licensed under the **MIT + NO CLAUDE License (MITNC-1.0)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`). See [LICENSE](LICENSE) for full terms.
