"""Smoke tests verifying the FloorWatch dashboard HTML, CSS, ESM graph, DOM IDs, and boot APIs."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.alerts.dispatcher import AlertDispatcher
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = ROOT / "backend" / "app" / "static"
JS_DIR = STATIC_DIR / "js"
INDEX_HTML = STATIC_DIR / "index.html"
STYLES_CSS = STATIC_DIR / "styles.css"

_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_CSS_IMPORT_RE = re.compile(
    r'@import\s+(?:url\(\s*["\']?([^"\')]+)["\']?\s*\)|["\']([^"\']+)["\'])'
)
_JS_FROM_IMPORT_RE = re.compile(r'\bfrom\s+["\'](\./[^"\']+)["\']')
_JS_SIDE_EFFECT_IMPORT_RE = re.compile(r'^[ \t]*import\s+["\'](\./[^"\']+)["\']', re.MULTILINE)
_GET_ELEMENT_BY_ID_RE = re.compile(r'document\.getElementById\(\s*["\']([^"\']+)["\']\s*\)')
_HTML_ID_RE = re.compile(r'\bid\s*=\s*["\']([^"\']+)["\']')

REQUIRED_INDEX_IDS = (
    "tab-monitor",
    "tab-suggestions",
    "tab-diagnostics",
    "fx-regal",
    "fx-alch",
    "btn-fx-all",
    "import-modal",
    "monitor-sidebar",
    "filter-limit",
    "btn-pause-feed",
    "btn-open-guide",
    "guide-modal",
    "btn-toggle-sidebar",
    "btn-density",
    "active-filter-chips",
    "btn-sug-generate",
    "stat-curve-panel",
)

CORE_BOOT_ENDPOINTS = (
    "/api/health",
    "/api/fx",
    "/api/alerts/status",
    "/api/watchlists",
    "/api/events",
    "/api/suggestions",
    "/api/logs",
    "/api/logs/export",
    "/api/market/status",
)


@pytest.fixture()
def smoke_client(tmp_path: Path):
    app = create_app(
        db_path=tmp_path / "smoke.db",
        models_dir=tmp_path / "models",
        alert_dispatcher=AlertDispatcher(
            audio_player=lambda _p, _t: None,
            webhook_url="",
            muted=True,
        ),
        enable_startup_fx_refresh=False,
    )
    with TestClient(app) as client:
        yield client


def test_index_html_has_required_ids(smoke_client: TestClient) -> None:
    resp = smoke_client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert "no-store" in resp.headers.get("cache-control", "")
    html_ids = set(_HTML_ID_RE.findall(resp.text))
    missing = [elem_id for elem_id in REQUIRED_INDEX_IDS if elem_id not in html_ids]
    assert not missing, f"Missing required IDs in index.html: {missing}"


def test_static_js_disables_browser_cache(smoke_client: TestClient) -> None:
    resp = smoke_client.get("/static/js/api.js")
    assert resp.status_code == 200
    assert "no-store" in resp.headers.get("cache-control", "")
    assert resp.headers.get("pragma") == "no-cache"


def test_styles_css_and_imports_return_200(smoke_client: TestClient) -> None:
    resp = smoke_client.get("/static/styles.css")
    assert resp.status_code == 200
    css_text = _BLOCK_COMMENT_RE.sub("", resp.text)

    matches = _CSS_IMPORT_RE.findall(css_text)
    import_targets = [url_part or quoted_part for url_part, quoted_part in matches]
    assert import_targets, "Expected at least one @import partial in styles.css"

    for target in import_targets:
        cleaned = target.split("?", 1)[0].split("#", 1)[0].strip()
        if cleaned.startswith("/"):
            http_path = cleaned
            disk_path = STATIC_DIR / cleaned.removeprefix("/static/").lstrip("/")
        else:
            http_path = f"/static/{cleaned.lstrip('./')}"
            disk_path = (STYLES_CSS.parent / cleaned).resolve()
        assert disk_path.is_file(), f"CSS import missing on disk: {cleaned} -> {disk_path}"
        partial_resp = smoke_client.get(http_path)
        assert partial_resp.status_code == 200, f"CSS import failed ({http_path}): {partial_resp.status_code}"


def test_js_modules_and_relative_imports_return_200(smoke_client: TestClient) -> None:
    js_files = sorted(JS_DIR.glob("*.js"))
    assert js_files, f"No JS ES modules found in {JS_DIR}"

    for js_file in js_files:
        http_path = f"/static/js/{js_file.name}"
        resp = smoke_client.get(http_path)
        assert resp.status_code == 200, f"JS module failed ({http_path}): {resp.status_code}"

        raw_text = js_file.read_text(encoding="utf-8")
        cleaned_text = _BLOCK_COMMENT_RE.sub("", raw_text)
        rel_targets = set(_JS_FROM_IMPORT_RE.findall(cleaned_text))
        rel_targets.update(_JS_SIDE_EFFECT_IMPORT_RE.findall(cleaned_text))

        for rel in sorted(rel_targets):
            rel_no_query = rel.split("?", 1)[0].split("#", 1)[0]
            target_path = (js_file.parent / rel_no_query).resolve()
            assert target_path.is_file(), f"{js_file.name} imports missing file: {rel} -> {target_path}"
            static_rel = target_path.relative_to(STATIC_DIR).as_posix()
            target_resp = smoke_client.get(f"/static/{static_rel}")
            assert target_resp.status_code == 200, (
                f"{js_file.name} import {rel} returned {target_resp.status_code} at /static/{static_rel}"
            )


def test_main_and_fx_audio_dom_ids_exist_in_index_html() -> None:
    html_text = INDEX_HTML.read_text(encoding="utf-8")
    html_ids = set(_HTML_ID_RE.findall(html_text))

    for filename in ("main.js", "fx_audio.js"):
        js_path = JS_DIR / filename
        assert js_path.is_file(), f"Expected JS file missing: {js_path}"
        js_text = _BLOCK_COMMENT_RE.sub("", js_path.read_text(encoding="utf-8"))
        referenced_ids = sorted(set(_GET_ELEMENT_BY_ID_RE.findall(js_text)))
        assert referenced_ids, f"Expected getElementById references in {filename}"
        missing = [elem_id for elem_id in referenced_ids if elem_id not in html_ids]
        assert not missing, f"{filename} references IDs missing from index.html: {missing}"


@pytest.mark.parametrize("endpoint", CORE_BOOT_ENDPOINTS)
def test_core_boot_api_endpoints(smoke_client: TestClient, endpoint: str) -> None:
    resp = smoke_client.get(endpoint)
    assert resp.status_code == 200, f"{endpoint} returned {resp.status_code}: {resp.text}"
    assert "application/json" in resp.headers.get("content-type", "")
    payload = resp.json()
    assert payload is not None
    if endpoint == "/api/health":
        assert payload.get("status") == "ok"
