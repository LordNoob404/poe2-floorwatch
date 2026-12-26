"""Unit tests for P2 #20 (UI info tooltips) and P2 #21 (currency aliases & FX UX)."""

from __future__ import annotations

import base64
import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from app.features.direct_url import build_direct_trade_url
from app.fx.slugs import canonicalize_slug, is_known_slug

REPO_ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = REPO_ROOT / "backend" / "app" / "static"


def _decode_trade_query(url: str) -> dict[str, Any]:
    token = url.rstrip("/").rsplit("/", 1)[-1]
    raw = gzip.decompress(base64.urlsafe_b64decode(token.encode("ascii")))
    return json.loads(raw.decode("utf-8"))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("alchs", "alch"),
        ("ALCHS", "alch"),
        ("regals", "regal"),
        ("greater-regal", "greater-regal-orb"),
        ("Greater Regal", "greater-regal-orb"),
        ("perfect-regal", "perfect-regal-orb"),
        ("greater-exalt", "greater-exalted-orb"),
        ("perfect-exalt", "perfect-exalted-orb"),
        ("greater-chaos", "greater-chaos-orb"),
        ("perfect-chaos", "perfect-chaos-orb"),
        ("vaal-orbs", "vaal"),
        ("chaos-orbs", "chaos"),
        ("divine-orbs", "divine"),
        ("exalted-orbs", "exalted"),
        ("regal_orb", "regal"),
    ],
)
def test_currency_aliases_canonicalize_to_known_slugs(raw: str, expected: str) -> None:
    resolved = canonicalize_slug(raw)
    assert resolved == expected
    assert is_known_slug(resolved)


@pytest.mark.parametrize(
    ("raw_currency", "expected_option"),
    [
        ("alchs", "alch"),
        ("regals", "regal"),
        ("div", "divine"),
        ("Divine Orb", "divine"),
        ("greater-regal", "greater-regal-orb"),
        ("perfect-chaos", "perfect-chaos-orb"),
        ("custom-orb", "custom-orb"),
    ],
)
def test_direct_url_canonicalizes_price_currency(raw_currency: str, expected_option: str) -> None:
    url = build_direct_trade_url(
        search_url="https://www.pathofexile.com/trade2/search/poe2/Standard/abc",
        league="Standard",
        item_name="Headhunter",
        base_type="Heavy Belt",
        price_amount=5,
        price_currency=raw_currency,
    )
    assert url is not None
    query = _decode_trade_query(url)
    assert query["filters"]["trade_filters"]["filters"]["price"] == {
        "option": expected_option,
        "min": 5,
        "max": 5,
    }


def test_direct_url_drops_invalid_currency_slug() -> None:
    url = build_direct_trade_url(
        search_url="https://www.pathofexile.com/trade2/search/poe2/Standard/abc",
        league="Standard",
        item_name="Headhunter",
        base_type="Heavy Belt",
        price_amount=5,
        price_currency="invalid$slug!",
    )
    assert url is not None
    query = _decode_trade_query(url)
    assert "price" not in query.get("filters", {}).get("trade_filters", {}).get("filters", {})


def test_index_html_fx_bar_and_floor_info_tips() -> None:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for elem_id in ('id="fx-regal"', 'id="fx-alch"', 'id="btn-fx-all"', 'id="fx-all-panel"', 'id="fx-all-list"'):
        assert elem_id in html
    assert "info-tip" in html
    assert "Pareto Floor" in html and "dominance floor" in html.lower()
    assert "Model Floor" in html and "quantile regression" in html.lower()
    assert "Effective Floor" in html and "min consensus" in html.lower()


def test_fx_audio_all_fx_dropdown_and_css() -> None:
    fx_js = (STATIC_DIR / "js" / "fx_audio.js").read_text(encoding="utf-8")
    for token in ("fx-regal", "fx-alch", "btn-fx-all", "fx-all-panel", "fx-all-list", "fxAllBound", "Escape", "volumes"):
        assert token in fx_js
    assert "b[1] - a[1]" in fx_js

    layout_css = (STATIC_DIR / "css" / "layout.css").read_text(encoding="utf-8")
    for selector in (".fx-all-wrap", ".fx-all-panel", ".info-tip", ".info-tip-down", ".info-tip-end"):
        assert selector in layout_css


def test_info_tips_in_watchlist_desired_and_feed_modules() -> None:
    wl_js = (STATIC_DIR / "js" / "watchlist_card.js").read_text(encoding="utf-8")
    assert "Top Price Drivers" in wl_js
    assert "Spearman" in wl_js
    assert "residuals" in wl_js
    assert "makeInfoTip" in wl_js

    des_js = (STATIC_DIR / "js" / "desired_editor.js").read_text(encoding="utf-8")
    assert "Desired Mods & Fit Gate" in des_js
    assert "Layer B" in des_js and "P20/P50" in des_js
    assert "1.5x" in des_js
    assert "80%" in des_js
    assert "market_only" in des_js and "fit_and_deal" in des_js and "require_desired_mins" in des_js

    feed_js = (STATIC_DIR / "js" / "feed.js").read_text(encoding="utf-8")
    detail_js = (STATIC_DIR / "js" / "feed_detail.js").read_text(encoding="utf-8")
    assert "DEAL_SCORE_TIP" in feed_js and "makeInfoTip" in feed_js
    assert "0–100" in detail_js and "SNR (σ)" in detail_js and "bucket σ" in detail_js
    assert "info-tip" in detail_js


def test_modified_production_files_under_400_lines() -> None:
    prod_files = [
        REPO_ROOT / "backend" / "app" / "fx" / "slugs.py",
        REPO_ROOT / "backend" / "app" / "features" / "direct_url.py",
        STATIC_DIR / "index.html",
        STATIC_DIR / "js" / "fx_audio.js",
        STATIC_DIR / "js" / "watchlist_card.js",
        STATIC_DIR / "js" / "desired_editor.js",
        STATIC_DIR / "js" / "feed.js",
        STATIC_DIR / "js" / "feed_detail.js",
        STATIC_DIR / "css" / "layout.css",
        STATIC_DIR / "css" / "components.css",
        STATIC_DIR / "css" / "watchlists.css",
    ]
    for path in prod_files:
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        assert line_count <= 400, f"{path} has {line_count} lines (> 400)"
