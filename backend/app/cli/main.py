"""Argument parser and dispatcher for the read-only PoE2 FloorWatch CLI."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from app.cli.commands_audit import cmd_anomalies, cmd_doctor
from app.cli.commands_browse import cmd_listings, cmd_logs
from app.cli.commands_diff import cmd_diff
from app.cli.commands_inspect import cmd_inspect
from app.cli.commands_model import cmd_model
from app.cli.commands_status import cmd_feed, cmd_status
from app.cli.store import DEFAULT_API_URL, CliContext
from app.db.database import DEFAULT_DB_PATH
from app.ml.quantile_model import DEFAULT_MODELS_DIR


def _build_global_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit structured JSON output")
    parent.add_argument("--compact", action="store_true", default=argparse.SUPPRESS, help="Emit single-line compact JSON (with --json)")
    parent.add_argument("--db", type=Path, default=argparse.SUPPRESS, help=f"SQLite DB path (default: {DEFAULT_DB_PATH})")
    parent.add_argument("--models", type=Path, default=argparse.SUPPRESS, help=f"Models dir (default: {DEFAULT_MODELS_DIR})")
    parent.add_argument("--api-url", default=argparse.SUPPRESS, help=f"Local API base URL (default: {DEFAULT_API_URL})")
    return parent


def build_parser() -> argparse.ArgumentParser:
    common = _build_global_parent()
    parser = argparse.ArgumentParser(
        prog="floorwatch-cli",
        description="Strictly read-only inspection, anomaly hunting, and debug CLI for PoE2 FloorWatch.",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", parents=[common], help="Check live API health, DB counts, FX, models, and watchlists")
    p_status.set_defaults(handler=cmd_status)

    p_doc = sub.add_parser("doctor", parents=[common], help="One-shot health triage with verdict and next-step commands")
    p_doc.add_argument("--hours", type=float, default=72.0)
    p_doc.add_argument("--sample-listings", type=int, default=200)
    p_doc.set_defaults(handler=cmd_doctor)

    p_feed = sub.add_parser("feed", parents=[common], help="Show latest live_events (what the user sees in the feed)")
    p_feed.add_argument("--limit", type=int, default=20)
    p_feed.add_argument("--item", default=None, help="Case-insensitive item name substring")
    p_feed.add_argument("--search-id", default=None, help="Search ID prefix filter")
    p_feed.add_argument("--min-tier", type=int, default=0)
    p_feed.add_argument("--hours", type=float, default=None, help="Only events received in last N hours")
    p_feed.add_argument("--mode", choices=("dual", "pareto_only"), default=None)
    p_feed.add_argument("--live-api", action="store_true", help="Fetch directly from GET /api/events instead of SQLite")
    p_feed.set_defaults(handler=cmd_feed)

    p_listings = sub.add_parser("listings", parents=[common], help="Inspect stored listings and parsed mods")
    p_listings.add_argument("--item", default=None)
    p_listings.add_argument("--search-id", default=None)
    p_listings.add_argument("--limit", type=int, default=25)
    p_listings.add_argument("--sort", choices=("price", "net", "indexed"), default="price")
    p_listings.add_argument("--active-only", action="store_true")
    p_listings.add_argument("--corrupted", choices=("any", "true", "false"), default="any")
    p_listings.add_argument("--sockets", type=int, default=None)
    p_listings.add_argument("--status", default=None, help="Filter lifecycle_status")
    p_listings.set_defaults(handler=cmd_listings)

    p_inspect = sub.add_parser("inspect", parents=[common], help="Deep X-ray on a single listing (supports ID prefix)")
    p_inspect.add_argument("listing_id", help="Exact listing ID or unique prefix")
    p_inspect.add_argument("--rescore", action="store_true", help="Dry-run live rescoring against current pool and model")
    p_inspect.add_argument("--raw", action="store_true", help="Include scrubbed raw trade JSON in JSON output")
    p_inspect.set_defaults(handler=cmd_inspect)

    p_model = sub.add_parser("model", parents=[common], help="Inspect model snapshot, .pkl bundle, and bucket stats")
    p_model.add_argument("selector", help="search_id, prefix, item name, or label")
    p_model.add_argument("--probe", action="store_true", help="Run live model predictions across buckets and top driver")
    p_model.set_defaults(handler=cmd_model)

    p_diff = sub.add_parser("diff", parents=[common], help="Dry-run rescore latest live_events for a watchlist")
    p_diff.add_argument("selector", help="search_id, prefix, item name, or label")
    p_diff.add_argument("--limit", type=int, default=15)
    p_diff.add_argument("--min-tier", type=int, default=0)
    p_diff.add_argument("--only-changed", action="store_true")
    p_diff.set_defaults(handler=cmd_diff)

    p_anom = sub.add_parser("anomalies", parents=[common], help="Hunt anomalies across models, feed, parser, outliers, and FX/logs")
    p_anom.add_argument("--hours", type=float, default=72.0)
    p_anom.add_argument("--sample-listings", type=int, default=200)
    p_anom.add_argument("--all-listings", action="store_true")
    p_anom.add_argument("--item", default=None)
    p_anom.add_argument("--fail-on-high", action="store_true", help="Exit with status 2 if any high-severity anomaly is found")
    p_anom.set_defaults(handler=cmd_anomalies)

    p_logs = sub.add_parser("logs", parents=[common], help="Inspect scrubbed app_logs entries from SQLite")
    p_logs.add_argument("--level", default=None)
    p_logs.add_argument("--scope", default=None)
    p_logs.add_argument("--q", default=None)
    p_logs.add_argument("--search-id", default=None)
    p_logs.add_argument("--hours", type=float, default=None)
    p_logs.add_argument("--limit", type=int, default=50)
    p_logs.set_defaults(handler=cmd_logs)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(getattr(args, "db", DEFAULT_DB_PATH))
    models_dir = Path(getattr(args, "models", DEFAULT_MODELS_DIR))
    api_url = str(getattr(args, "api_url", DEFAULT_API_URL))
    json_mode = bool(getattr(args, "json", False))
    compact = bool(getattr(args, "compact", False))
    ctx = CliContext(db_path=db_path, models_dir=models_dir, api_url=api_url, json_mode=json_mode, compact=compact)

    try:
        return int(args.handler(ctx, args))
    except (FileNotFoundError, ValueError) as exc:
        if json_mode:
            print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
