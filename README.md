# PoE2 FloorWatch

Passive Firefox MV3 extension paired with a local Python pricing and anomaly-detection engine for Path of Exile 2 Instant Buyout trade searches.

## Overview

PoE2 FloorWatch monitors user-selected trade searches in real time, normalizes prices across currencies, scores incoming listings against both a structural-bucket order-book floor and a monotonic dual-quantile regression model (`q=0.20` clearing floor + `q=0.50` fair value), and emits tiered local audio/dashboard (and optional Discord) alerts based on `(Discount %, Absolute Savings, Roll Top %)`.

## Key Guardrails

- **Strictly read-only:** Never clicks buttons, whispers sellers, teleports to hideouts, modifies trade requests, or automates in-game actions.
- **Passive live capture, rate-limit-safe bootstrap:** Live search hits are tapped passively via Firefox `webRequest.filterResponseData()`. Active `/fetch/` calls happen only on explicit user-triggered bootstrap runs and strictly obey `X-Rate-Limit-*` headers and `Retry-After`.
- **Localhost isolation:** Backend binds strictly to `127.0.0.1:8787`. Extension `host_permissions` are locked to `pathofexile.com`, `pathofexile2.com`, and `127.0.0.1:8787`.
- **Raw price preservation:** Always preserves `price_amount`, `price_currency`, `indexed_at`, and `raw_json` alongside normalized Exalt values.
- **Cross-league FX safety:** Uncached leagues are quarantined instead of borrowing FX rates from another league.

## Architecture

- `backend/` — FastAPI + SQLite (WAL) + `poe.ninja` / `poe2scout` FX service + resilient PoE2 trade2 feature extractor + exact Fisher χ² roll percentiles + Pareto dominance floor + bucket-centered monotonic dual-quantile `HistGradientBoostingRegressor` + WAV chime/Discord dispatcher + zero-build SSE dashboard.
- `extension/` — Plain-JS Firefox MV3 extension (`manifest.json`, `ratelimit.js`, `bootstrapper.js`, `background.js`, `content.js`, `popup.html`, `popup.js`).
- `docs/CONTRACTS.md` — Frozen API, SQLite, FX, and V1.1 enhancement contracts.
- `tests/` — Unit tests, E2E acceptance gates, and trade2/FX fixtures.

## Quick Start

### 1. Backend Setup (Python 3.13 + `uv`)

```powershell
uv venv --python 3.13 backend\.venv
uv pip install --python backend\.venv\Scripts\python.exe -e "backend[dev]"
backend\.venv\Scripts\python.exe backend\run.py
```

Open `http://127.0.0.1:8787` for the live dashboard. Optionally set `DISCORD_WEBHOOK_URL` before running to enable non-blocking Discord webhook embeds.

### 2. Firefox Extension

Open `about:debugging#/runtime/this-firefox` → **Load Temporary Add-on** → select `extension\manifest.json`.

## Running Tests

```powershell
# Backend unit & E2E acceptance gates
backend\.venv\Scripts\python.exe -m pytest tests -v

# Extension rate-limiter & bootstrapper tests
node --test extension\tests\ratelimit.test.mjs
```

## License

Licensed under the **MIT + NO CLAUDE License (MITNC-1.0)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`). See [LICENSE](LICENSE) for full terms.
