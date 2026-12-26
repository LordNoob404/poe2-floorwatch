# `poe2-floorwatch` Frozen Contracts (V1)

> **Fixture Provenance Note:** `tests/fixtures/fx_poeninja_sample.json` is a live capture from
> `https://poe.ninja/poe2/api/economy/exchange/current/overview?league=Conquerors%20of%20Wraeclast&type=Currency`.
> The three trade2 fixtures (`search_response.json`, `liminal_coil_fetch.json`, `alphas_howl_fetch.json`)
> are high-fidelity, schema-faithful autonomous captures built from documented PoE2 trade2 API payloads.
> They can be hot-swapped directly with Firefox DevTools captures at any time without code changes.

---

## 1. SQLite Schema (`backend/app/db/database.py`)

Mode: `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;`

Tables:
- `watchlists(search_id PK, label, league, search_url, instant_buyout_only, config_json, created_at, last_bootstrapped_at, listing_count)`
- `fx_rates(league, currency_slug, exalt_value, volume_exalt, provider, fetched_at, PRIMARY KEY(league, currency_slug))`
- `listings(listing_id, search_id FK, indexed_at, first_seen_at, last_seen_at, gone_at, estimated_sold, price_amount, price_currency, price_exalt, fx_status, has_buyout_fee, source, features_json, raw_json, PRIMARY KEY(search_id, listing_id))`
- Index: `idx_listings_search_fx ON listings(search_id, fx_status, has_buyout_fee)`
- `model_snapshots(id PK AUTOINCREMENT, search_id FK, trained_at, sample_count, mode, cv_pinball_loss, cv_mdape, feature_schema_json, artifact_path)`
- `live_events(id PK AUTOINCREMENT, search_id FK, listing_id, item_name, received_at, price_amount, price_currency, listed_exalt, pareto_floor_exalt, model_floor_exalt, effective_floor_exalt, discount_pct, abs_savings_exalt, roll_top_pct, tier, alert_dispatched, explanation_json, UNIQUE(search_id, listing_id, price_amount, price_currency))`

Raw prices (`price_amount`, `price_currency`, `indexed_at`, `raw_json`) are always preserved verbatim.

---

## 2. Live-Verified FX Provider Schemas

### Primary: `poe.ninja`
- Leagues: `GET https://poe.ninja/poe2/api/economy/leagues` -> list of `{"id": str, "name": str}` (default index 0; case-insensitive match).
- Overview: `GET https://poe.ninja/poe2/api/economy/exchange/current/overview?league={league}&type=Currency`
  - Root keys: `core`, `lines`, `items` (`items` is a **list**, not a dict).
  - `core`: `{"primary": "divine", "secondary": "exalted", "rates": {"exalted": 351.0, "chaos": 25.15}, "items": [...]}`
  - `lines`: list of `{"id": str, "primaryValue": float, "volumePrimaryValue": float, "maxVolumeCurrency": str, "maxVolumeRate": float, "sparkline": {...}}`
  - Conversion to Exalts when `core.primary != "exalted"`:
    - `primary_to_exalt = core["rates"]["exalted"]` (fallback: `1.0 / exalted_line["primaryValue"]`).
    - For each line: `exalt_value = line["primaryValue"] * primary_to_exalt`, `volume_exalt = line["volumePrimaryValue"] * primary_to_exalt`.
    - Always ensure `"exalted": 1.0` and `core["primary"]: primary_to_exalt`.

### Fallback: `poe2scout`
- Leagues: `GET https://api.poe2scout.com/poe2/Leagues` -> list of objects with **PascalCase** keys (`Value`, `ShortName`, `IsCurrent`, `DivinePrice`, `ChaosDivinePrice`).
- Currencies: `GET https://api.poe2scout.com/poe2/Leagues/{league}/Currencies/ByCategory?category=currency&perPage=100`
  - Root keys (PascalCase): `CurrentPage`, `Pages`, `Total`, `Items`
  - Item keys (PascalCase): `ApiId`, `Text`, `CurrentPrice` (already in Exalted Orbs when `BaseCurrencyApiId == "exalted"`), `CurrentQuantity`.
- Both providers must send `User-Agent: poe2-floorwatch/1.0 (local personal tool)` with a 5s timeout.
- Low-liquidity threshold: `volume_exalt < 50.0` (except `exalted`) or unmapped slug -> `fx_status = "quarantined"`, `price_exalt = None`.

---

## 3. PoE2 Trade2 Extractor Resilience Rules

Because GGG may vary field placement across patches/items, `PoE2FeatureExtractor` must support:
1. **Instant Buyout detection (`has_buyout_fee`):** `True` when `listing.get("fee")` is a non-empty dict or positive number (`> 0`), OR `listing.get("method") == "instant"`.
2. **Granted Skill level (`granted_skill_level`):** Scan `item.get("grantedSkills")` AND `item.get("properties")` for regex `Level\s+(\d+)` in `name`, or numeric `level` key, or `"values"` entries containing `"Level X"`. Default `0`.
3. **Mod metadata:** Support both `item["extended"]["mods"]` and `item["mods"]`.
4. **Magnitudes:** Coerce `min` / `max` values from `str`, `int`, or `float`.
5. **Hash index entries:** Support both `[stat_hash, [idx, ...]]` (standard GGG format) and `[stat_hash, idx]`.
6. **Damage range mods:** Average `Adds X to Y ...` to `(X + Y) / 2.0`.
7. **Rarity normalization:** Prefer `item.get("rarity")` (lowercased); fallback to `frameType` (`3 -> "unique"`, `2 -> "rare"`, `1 -> "magic"`, `0 -> "normal"`). Distinguish `"runic-unique"` if present.
8. **Missing price:** Gracefully set `price_amount = None`, `price_currency = None` (FX service marks `fx_status = "missing_price"`).

---

## 4. HTTP API & SSE Contracts (`127.0.0.1:8787`)

| Method & Path | Response |
| --- | --- |
| `GET /api/health` | `HealthResponse` |
| `POST /api/watchlists/bootstrap` | `BootstrapResponse` |
| `POST /api/watchlists/{search_id}/live-hit` | `LiveHitResponse` |
| `GET /api/watchlists` | `list[WatchlistSummary]` |
| `PATCH /api/watchlists/{search_id}/config` | `WatchlistSummary` |
| `GET /api/events?search_id=&min_tier=0&limit=100` | `list[ScoredHit]` |
| `GET /api/events/stream` | `text/event-stream` (`live_hit`, `bootstrap_done`, `fx_updated`) |
| `GET /api/fx?league=` | `FXSnapshot` |
| `POST /api/fx/refresh` | `FXSnapshot` |
| `POST /api/alerts/test` | `AlertTestResponse` |
| `POST /api/alerts/mute` | `MuteResponse` |
| `GET /api/alerts/status` | `MuteResponse` |

Frozen Python models and `Protocol` interfaces live in `backend/app/schemas.py`.

---

## 5. Alert Deduplication Rule
- Tier 0: never dispatches audio/Discord; logged to `live_events` and streamed over SSE.
- Tier 1–3 with `fx_status == "ok"`: dispatch unless a previous alerted event (`alert_dispatched = 1`) exists for the same `(search_id, listing_id)` with `new_listed_exalt > last_alerted_exalt * 0.95` (i.e., only re-alert on a `>= 5%` price drop).
- `live_events` enforces `UNIQUE(search_id, listing_id, price_amount, price_currency)` — repository must use `INSERT OR IGNORE` so duplicate hits never raise `IntegrityError`.

---

## 6. Guardrails
- Strictly read-only: never click buttons, whisper sellers, or modify trade site requests.
- Backend binds strictly to `127.0.0.1:8787`.
- Extension `host_permissions` locked to `pathofexile.com`, `pathofexile2.com`, and `127.0.0.1:8787`.
- Classic JS scripts in `extension/` must not use top-level ESM `export` statements (use `globalThis` + conditional `module.exports` for Node testing).

---

## 7. V1.1 Enhancements (Backward-Compatible Additive Contracts)

1. **Exact Fisher Combined Roll Percentile:** Variable explicit mod upper-tail probabilities combine via Fisher's $\chi^2_{2k}$ survival function (`scipy.stats.chi2.sf(-2 * sum(log(p_i)), df=2*k) * 100`) instead of naive `prod(p_i)` so roll percentages stay calibrated across 1–6 mod items.
2. **Bucket-Centered Monotonic Dual-Quantile Model (`q=0.20` & `q=0.50`):**
   - Training uses live `indexed_at` age calculation (never frozen ingest `age_hours`), exponential time-decay weighting (`half-life = 48h`, min `0.05`), and robust per-bucket log-space MAD upper-tail outlier fencing (`median + 3.5 * max(1.4826 * MAD, 0.15)`).
   - Both `q=0.20` and `q=0.50` GBDTs fit residuals over structural-bucket baselines (`>= 8` rows, else global quantile) with native `monotonic_cst` (`+1` on `log1p(age_hours)`, `granted_skill_level`, `socket_count`, `quality`, and higher-is-better mods; `-1` on `"lower"` polarity overrides).
   - StratifiedKFold OOF predictions produce `cv_coverage`, `cv_skill_score`, `oof_sigma`, and conformal calibration shift `cal_shift_log` (clamped `[-0.25, 0.25]`). If `cv_skill_score < -0.05`, inference gracefully falls back to the calibrated bucket baseline.
   - `ScoredHit` exposes `model_median_exalt`, `spread_ratio`, and `snr_sigma`; `WatchlistSummary` exposes `cv_coverage`, `cv_skill_score`, and `oof_sigma` (stored in `model_snapshots.feature_schema_json["diagnostics_extra"]` with zero DB migration).
3. **Robust Pareto Floor & Soft Utility-Ball Fallback:**
   - Pre-filters `(skill, sock)` before parsing mod dicts; requires full coverage for uniques / `<= 3` mods and `>= ceil(0.8 * k)` coverage for multi-mod rares; includes variable enchant rolls.
   - 1-outlier trim: when `len(selected) >= 5` and `selected[0].price < 0.65 * selected[1].price`, uses `selected[1]` and sets `pareto_outlier_trimmed = True`.
   - When strict Pareto finds zero dominating comparables in a bucket with `>= 5` rows, falls back to Spearman-weighted utility-ball comparables (`u >= 0.95 * u_cand`), setting `pareto_soft = True`.
4. **Tier Gate Hardening & Passive Alert Gating:**
   - `WatchlistConfig.min_savings_exalt` is strictly enforced before Tier 1–3 evaluation.
   - `WatchlistConfig.min_snr_sigma` (default `1.5`) caps `tier <= 1` when `mode == "dual"`, `pareto_floor_exalt is None`, and `snr_sigma < min_snr_sigma`.
   - Audio/Discord alerts dispatch only when `source == "live"` or `WatchlistConfig.alert_on_passive == True`.
5. **Cross-League FX Safety, Indexing & Async Performance:**
   - `FXService.normalize()` never falls back across different leagues (quarantines uncached leagues); `refresh_if_stale` is serialized with `asyncio.Lock()`.
   - `Poe2ScoutProvider.fetch_rates()` paginates up to `min(Pages, 5)` pages.
   - `live_events` adds `idx_live_events_dedup` and `idx_live_events_feed`.
   - Routes maintain an in-memory per-watchlist `active_cache`, batch SQLite writes/dedup lookups on multi-item `/live-hit`, re-normalize stored raw prices against current FX on `/bootstrap`, offload `scorer.train()` via `asyncio.to_thread()`, and dispatch Discord webhooks in background tasks via a persistent `httpx.AsyncClient`.
6. **Extension Reliability:** MV3 `handleFetchResponse` lazily loads session storage on wake-up; `activeBootstrapUrls` remains set until `response.json()` finishes; local backend fetches have timeouts; `content.js` uses a bounded `Map` + `MutationObserver` for delayed/virtualized Vue DOM rows.

---

## 8. V1.2 / V1.3 Enhancements (Audit Fixes, Discrete Stats, Survival Weighting & UX)

1. **Exact Discrete DP Roll Percentiles & Value-Weighted Roll Rank:**
   - Variable explicit mods with integer discrete bounds (`1 <= span <= 500`, `k <= 8`) compute exact discrete tail probability via 1D NumPy PMF convolution (`P(sum(round(-100 * w_i * ln((r_i+1)/N_i))) >= cand_score) * 100`).
   - Continuous / large-span fallback uses mid-$p$ Fisher $\chi^2_{2k}$ (`p_mid = (b - v + 0.5) / (b - a + 1.0)`).
   - `ScoredHit.weighted_roll_top_pct` applies Spearman `mod_weights` so high-value rolls outrank filler mods.
2. **Dedup Conflict Fix & Disappearance / Survival Tracking:**
   - `live_events` uses `ON CONFLICT(search_id, listing_id, price_amount, price_currency) DO UPDATE SET alert_dispatched = MAX(...), received_at = excluded.received_at, explanation_json = excluded.explanation_json` so passive-then-live transitions never loop alerts.
   - `BootstrapRequest.all_result_ids` lets the backend mark absent previously active listings `gone_at = now` (setting `estimated_sold = 1` when `gone_at - first_seen_at <= 6h`), evicting them from `active_cache` while up-weighting `estimated_sold` listings (`2.5x`) in quantile training to reduce survivor bias.
   - Reappearing listings reset `gone_at = NULL, estimated_sold = 0`.
3. **Hierarchical Empirical-Bayes Shrinkage & Safe Monotonicity:**
   - Bucket baselines (`q20`, `q50`) and per-bucket `oof_sigma` shrink recursively along `exact -> corr* -> enc:* -> sock* -> __global__` (`m = 5.0`), preventing unseen/small buckets from collapsing to global floors.
   - Drawback keywords (`reduced`, `less`, `slower`, `damage taken`, `cost`, `penalty`, `minus`) and strongly negative empirical Spearman correlations (`r < -0.25`, `n >= 10`) avoid blanket `monotonic_cst = +1` and surface `negative_mod_warnings`.
4. **Seller Deduplication, Gold Efficiency & Rare Gear Features:**
   - Pareto floor keeps only the lowest-priced listing per seller (`account_name`) before outlier trimming; quantile training scales weights by `1 / seller_count_in_bucket`.
   - `ExtractedItem` captures `account_name`, `fee_gold`, `socketed_rune_count`, `rune_mod_hashes`, `local_stats` (`dps`/`pdps`/`edps`/`ar`/`ev`/`es`/`aps`/`crit`), `affix_counts` (`prefix_count`, `suffix_count`, `open_prefixes`, `open_suffixes`), and `pseudo_stats` (`total_ele_res`, `total_all_res`, `total_attributes`). Signed bounds align unsigned `"reduced"` display lines.
   - `ScoredHit` exposes `fee_gold`, `expected_profit_exalt`, `exalt_per_10k_gold`, `deal_score` (`0..100`), and `bucket_sigma`.
5. **Lifecycle, Drift Detection & Simulation API:**
   - `POST /api/watchlists/{search_id}/retrain` -> `RetrainResponse`
   - `DELETE /api/watchlists/{search_id}` -> `DeleteWatchlistResponse`
   - `POST /api/watchlists/{search_id}/simulate` -> `SimulateResponse`
   - `POST /api/maintenance/prune` -> `{"pruned": int}` (deletes old `live_events` + `PRAGMA optimize`)
   - `WatchlistConfig` supports per-watchlist `muted` and `alert_cooldown_sec`; `WatchlistSummary` exposes `buckets`, `drift`, and `negative_mod_warnings`.
   - Unbootstrapped `/live-hit` returns HTTP `404` with structured detail `{"code": "watchlist_not_found", "search_id": ..., "message": ...}`.
6. **Extension & Dashboard Polish:**
   - Extension supports direct `/live` bookmarks, auto-labeling from fetched item names, amber `"!"` unbootstrapped badge, 5 MB capture buffer cap, full `all_result_ids` bootstrap upload, and $O(\text{visible})$ `querySelectorAll("[data-id]")` observer.
   - Dashboard adds feed-row polarity toggles + retrain, Deal Score / Ex-per-10k-Gold / Weighted Roll details, drift & drawback warnings, expandable Buckets Breakdown table, What-If threshold simulator, per-watchlist mute & cooldown, delete watchlist, optional browser Web Audio/Desktop Notification toggle, and `start_floorwatch.ps1`.
