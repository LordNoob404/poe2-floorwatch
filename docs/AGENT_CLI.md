# PoE2 FloorWatch — Agentic Debug & Inspection CLI (`docs/AGENT_CLI.md`)

`floorwatch.ps1` (wrapping `backend/cli.py` / `python -m app.cli`) is a **strictly read-only** diagnostic toolkit designed for both human operators and coding agents.

## Safety Guarantees

- **Read-Only SQLite:** Every DB connection uses URI `mode=ro` plus `PRAGMA query_only = ON`. It can safely inspect the live database while the FastAPI daemon is running and can never mutate rows, WAL files, or `.pkl` artifacts.
- **Secret Scrubbing:** All outputs (including `--raw`) redact `hideout_token`, `whisper_token`, `whisper`, `poesessid`, cookies, auth headers, and `#1234` account discriminators.
- **No Network Side Effects:** Only `status`, `doctor`, and `feed --live-api` make read-only `GET` requests to local `127.0.0.1:8787` (never to GGG or external APIs).

## Quick Invocation (PowerShell 5.1)

```powershell
# Preferred root wrapper
.\floorwatch.ps1 <command> [args] [--json] [--compact]

# Direct Python invocation
backend\.venv\Scripts\python.exe backend\cli.py <command> [args] [--json] [--compact]

# Module invocation (with PYTHONPATH=backend)
python -m app.cli <command> [args] [--json] [--compact]
```

### Global Flags (Accepted Before or After Subcommand)

| Flag | Default | Purpose |
| --- | --- | --- |
| `--json` | off | Emit structured JSON instead of tables |
| `--compact` | off | Single-line JSON (`separators=(",",":")`) to save LLM context tokens |
| `--db <path>` | `backend/data/floorwatch.db` | Override SQLite database path |
| `--models <path>` | `backend/data/models` | Override model artifact directory |
| `--api-url <url>` | `http://127.0.0.1:8787` | Override local FastAPI base URL |

## Command Matrix

| Command | Purpose | Key Flags | Exit Codes |
| --- | --- | --- | --- |
| `status` | Live API `/api/health`, DB size/counts, FX rates, backups, model `.pkl` status, watchlist summary | `--json`, `--compact` | `0` ok, `1` error |
| `doctor` | One-shot health triage combining API health + `anomalies` scan + suggested next commands | `--hours 72`, `--sample-listings 200` | `0` healthy, `1` degraded/API down, `2` critical (high anomalies) |
| `feed` | View exact latest `live_events` shown to the user | `--limit 20`, `--item`, `--search-id`, `--min-tier 0`, `--hours`, `--mode dual\|pareto_only`, `--live-api` | `0` ok, `1` error |
| `listings` | Browse stored listings with prices, net rune values, sockets, lifecycle, and mod preview | `--item`, `--search-id`, `--limit 25`, `--sort price\|net\|indexed`, `--active-only`, `--corrupted any\|true\|false`, `--sockets`, `--status` | `0` ok, `1` error |
| `inspect <id>` | Deep single-listing X-ray (exact ID or unique prefix): metadata, raw vs stored vs reparsed mod audit, event history | `--rescore` (dry-run current pool + model), `--raw` (scrubbed raw trade JSON) | `0` ok, `1` ambiguous/missing |
| `model <selector>` | Inspect latest snapshot + `.pkl` diagnostics (`use_gbdt`, `cv_skill`, `mdape`, `oof_sigma`, `cqr_z`, drivers) and empirical vs model bucket table | `--probe` (live predictions across buckets + top driver `[lo, mid, hi, vaal_over]` sweep) | `0` ok, `1` missing |
| `diff <selector>` | Bulk dry-run rescore latest `live_events` for a watchlist against the current pool and `.pkl` | `--limit 15`, `--min-tier 0`, `--only-changed` | `0` ok, `1` missing |
| `anomalies` | Five-part audit: model artifacts, feed anomalies, parser drift vs GGG templates, price/FX outliers, FX/log errors | `--hours 72`, `--sample-listings 200`, `--all-listings`, `--item`, `--fail-on-high` | `0` ok, `2` high found (with `--fail-on-high`) |
| `logs` | Query scrubbed SQLite `app_logs` | `--level`, `--scope`, `--q`, `--search-id`, `--hours`, `--limit 50` | `0` ok, `1` error |

## Agentic Debugging Playbooks

### 1. Abnormal Floors or False Tier 2/3 Alerts

```powershell
.\floorwatch.ps1 doctor --json --compact
.\floorwatch.ps1 feed --min-tier 1 --limit 20 --json --compact
.\floorwatch.ps1 inspect <listing_id_prefix> --rescore --json
.\floorwatch.ps1 model "Threaded Light" --probe
```

Look for:
- `mode == "pareto_only"` when the watchlist snapshot is `dual` (missing/stale `.pkl` or unloaded cache).
- `pareto_soft == true` or `comp_count <= 2` on a high-tier alert.
- `use_gbdt == false` or `oof_sigma > 1.2` in `model`.
- Flat or inverted `p20` values across `[lo, mid, hi, vaal_over]` in `model --probe`.

### 2. Mod-Parser Audit (Corrupted / Vaal / Multi-Enchant)

```powershell
.\floorwatch.ps1 anomalies --all-listings --json --compact
.\floorwatch.ps1 inspect <listing_id_prefix> --raw --json
```

`mod_audit` compares stored `features_json.mod_values` against a fresh `PoE2FeatureExtractor` pass backed by cached `ggg_static:stats` templates (`mismatch: true` / `DIFF`).

### 3. Verifying Scoring Changes Before & After Retrain

```powershell
.\floorwatch.ps1 diff "Threaded Light" --limit 20 --only-changed
.\floorwatch.ps1 diff "Liminal Coil" --limit 20 --json --compact
```

`diff` reports `changed`, `tier_upgraded`, `tier_downgraded`, and `mode_fixed` without touching SQLite.

### 4. Backend, FX, and Error-Log Triage

```powershell
.\floorwatch.ps1 status --json --compact
.\floorwatch.ps1 logs --level error --hours 24 --limit 30
.\floorwatch.ps1 feed --live-api --limit 10
```

## Notes for Agents on Windows PowerShell 5.1

- Chain dependent commands with `;` and check `$LASTEXITCODE` (do **not** use `&&` or `||`).
- Pass `--json --compact` when piping output into context-sensitive analysis.
- Pass unique 8–12 character listing ID prefixes to `inspect` to avoid wrapping 64-character hex IDs.
