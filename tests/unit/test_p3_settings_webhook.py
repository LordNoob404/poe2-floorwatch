"""Unit tests for P3 #24: persistent app_settings and bounded Discord webhook retries."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.alerts.dispatcher import AlertDispatcher
from app.db.repository import Repository
from app.main import create_app
from app.schemas import ScoredHit


SECRET_TOKEN = "SUPER_SECRET_WEBHOOK_TOKEN_987654"
SECRET_URL = f"https://discord.com/api/webhooks/123456789/{SECRET_TOKEN}"


def _make_hit(tier: int = 2) -> ScoredHit:
    return ScoredHit(
        listing_id="lst_p3",
        search_id="srch_p3",
        item_name="Alpha's Howl",
        base_type="Sinner Tricorne",
        listed_raw="10 exalted",
        listed_exalt=10.0,
        pareto_floor_exalt=25.0,
        model_floor_exalt=24.0,
        effective_floor_exalt=24.0,
        discount_pct=0.583,
        abs_savings_exalt=14.0,
        roll_top_pct=3.0,
        tier=tier,
        mode="dual",
        bucket_key="unique|corrupted=0|sockets=1",
        received_at="2026-12-26T09:00:00Z",
        fx_status="ok",
    )


def test_app_settings_crud(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "settings.db")
    try:
        assert repo.get_setting("missing.key") is None
        assert repo.get_setting("missing.key", "fallback") == "fallback"

        repo.set_setting("alerts.muted", True)
        assert repo.get_setting("alerts.muted", False) is True

        repo.set_setting("alerts.muted", False)
        assert repo.get_setting("alerts.muted", True) is False

        payload = {"nested": [1, 2, 3], "ratio": 0.25}
        repo.set_setting("ui.prefs", payload)
        assert repo.get_setting("ui.prefs") == payload

        repo.set_setting("nullable.key", None)
        assert repo.get_setting("nullable.key", "sentinel") is None

        assert repo.delete_setting("ui.prefs") is True
        assert repo.delete_setting("ui.prefs") is False
        assert repo.get_setting("ui.prefs", "gone") == "gone"

        # Corrupt JSON in DB should gracefully return default
        with repo._lock, repo._tx() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("corrupt.key", "{not-json", "2026-12-26T00:00:00+00:00"),
            )
        assert repo.get_setting("corrupt.key", "safe_default") == "safe_default"
    finally:
        repo.close()


def test_mute_persists_across_app_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    db_path = tmp_path / "restart.db"
    models_dir = tmp_path / "models"

    app1 = create_app(db_path=db_path, models_dir=models_dir, enable_startup_fx_refresh=False)
    with TestClient(app1) as client1:
        assert client1.get("/api/alerts/status").json() == {"muted": False}
        resp = client1.post("/api/alerts/mute", json={"muted": True})
        assert resp.status_code == 200
        assert resp.json() == {"muted": True}

    # Simulate restart with a brand new app instance pointing at the same SQLite DB
    app2 = create_app(db_path=db_path, models_dir=models_dir, enable_startup_fx_refresh=False)
    with TestClient(app2) as client2:
        assert client2.get("/api/alerts/status").json() == {"muted": True}
        resp2 = client2.post("/api/alerts/mute", json={"muted": False})
        assert resp2.status_code == 200
        assert resp2.json() == {"muted": False}

    app3 = create_app(db_path=db_path, models_dir=models_dir, enable_startup_fx_refresh=False)
    with TestClient(app3) as client3:
        assert client3.get("/api/alerts/status").json() == {"muted": False}


def test_webhook_env_precedence_and_db_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "webhook.db"
    models_dir = tmp_path / "models"
    db_url = "https://discord.com/api/webhooks/111/DB_FALLBACK_TOKEN"
    env_url = "https://discord.com/api/webhooks/222/ENV_OVERRIDE_TOKEN"

    repo = Repository(db_path)
    repo.set_setting("alerts.discord_webhook_url", db_url)
    repo.close()

    # Env var unset -> falls back to DB setting
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    app_fallback = create_app(
        db_path=db_path, models_dir=models_dir, enable_startup_fx_refresh=False
    )
    with TestClient(app_fallback):
        assert app_fallback.state.alerts.webhook_url == db_url

    # Env var blank whitespace -> still falls back to DB setting
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "   ")
    app_blank = create_app(
        db_path=db_path, models_dir=models_dir, enable_startup_fx_refresh=False
    )
    with TestClient(app_blank):
        assert app_blank.state.alerts.webhook_url == db_url

    # Env var populated -> strict precedence over DB setting
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", env_url)
    app_env = create_app(
        db_path=db_path, models_dir=models_dir, enable_startup_fx_refresh=False
    )
    with TestClient(app_env):
        assert app_env.state.alerts.webhook_url == env_url


def test_discord_429_json_retry_after_succeeds_and_clamps(tmp_path: Path) -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, json={"retry_after": 1.25})
        if attempts == 2:
            # Below 0.2 floor -> should clamp to 0.2
            return httpx.Response(429, json={"retry_after": 0.01})
        return httpx.Response(204)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            dispatcher = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url=SECRET_URL,
                audio_player=lambda p, t: None,
                http_client=client,
                max_retries=3,
                max_retry_delay=10.0,
                retry_sleep=fake_sleep,
            )
            ok = await dispatcher._post_webhook({"content": "test"})
            assert ok is True
            await dispatcher.aclose()

    asyncio.run(run())
    assert attempts == 3
    assert sleeps == pytest.approx([1.25, 0.2])


def test_discord_429_retry_after_header_fallback_and_max_clamp(tmp_path: Path) -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "999"}, content=b"not-json")
        return httpx.Response(200, json={"ok": True})

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            dispatcher = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url=SECRET_URL,
                audio_player=lambda p, t: None,
                http_client=client,
                max_retries=2,
                max_retry_delay=5.0,
                retry_sleep=fake_sleep,
            )
            ok = await dispatcher._post_webhook({"content": "test"})
            assert ok is True
            await dispatcher.aclose()

    asyncio.run(run())
    assert attempts == 2
    assert sleeps == pytest.approx([5.0])


def test_discord_5xx_and_transport_error_bounded_retry_without_secret_leak(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="app.alerts.dispatcher")

    # 1. Persistent 500 exhausts max_retries with exponential backoff
    s500_attempts = 0
    s500_sleeps: list[float] = []

    def handler_500(request: httpx.Request) -> httpx.Response:
        nonlocal s500_attempts
        s500_attempts += 1
        return httpx.Response(500, text=f"upstream error echoing {SECRET_URL}")

    # 2. Persistent TransportError whose message contains the secret URL
    tr_attempts = 0
    tr_sleeps: list[float] = []

    def handler_transport(request: httpx.Request) -> httpx.Response:
        nonlocal tr_attempts
        tr_attempts += 1
        raise httpx.ConnectError(f"failed connecting to {SECRET_URL}", request=request)

    # 3. Non-retryable 404 stops immediately
    s404_attempts = 0
    s404_sleeps: list[float] = []

    def handler_404(request: httpx.Request) -> httpx.Response:
        nonlocal s404_attempts
        s404_attempts += 1
        return httpx.Response(404, text=f"missing {SECRET_URL}")

    async def make_sleep(bucket: list[float]):
        async def _s(delay: float) -> None:
            bucket.append(delay)

        return _s

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_500)) as c500:
            d500 = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url=SECRET_URL,
                audio_player=lambda p, t: None,
                http_client=c500,
                max_retries=3,
                max_retry_delay=30.0,
                retry_sleep=await make_sleep(s500_sleeps),
            )
            assert await d500.dispatch(_make_hit(3)) is True
            await d500.flush()
            await d500.aclose()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_transport)) as ctr:
            dtr = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url=SECRET_URL,
                audio_player=lambda p, t: None,
                http_client=ctr,
                max_retries=2,
                max_retry_delay=30.0,
                retry_sleep=await make_sleep(tr_sleeps),
            )
            assert await dtr._post_webhook({"embeds": []}) is False
            await dtr.aclose()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_404)) as c404:
            d404 = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url=SECRET_URL,
                audio_player=lambda p, t: None,
                http_client=c404,
                max_retries=3,
                max_retry_delay=30.0,
                retry_sleep=await make_sleep(s404_sleeps),
            )
            assert await d404._post_webhook({"embeds": []}) is False
            await d404.aclose()

    asyncio.run(run())

    assert s500_attempts == 4
    assert s500_sleeps == pytest.approx([0.5, 1.0, 2.0])

    assert tr_attempts == 3
    assert tr_sleeps == pytest.approx([0.5, 1.0])

    assert s404_attempts == 1
    assert s404_sleeps == []

    # Secret URL and token must NEVER appear in any log record
    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert SECRET_TOKEN not in combined_logs
    assert SECRET_URL not in combined_logs
    assert "ConnectError" in combined_logs
    assert "HTTP 500" in combined_logs
    assert "HTTP 404" in combined_logs


def test_mute_endpoint_tolerates_minimal_fake_repo(tmp_path: Path) -> None:
    class FakeAlerts:
        def __init__(self) -> None:
            self._muted = False

        def set_muted(self, muted: bool) -> None:
            self._muted = bool(muted)

        def is_muted(self) -> bool:
            return self._muted

    class MinimalRepo:
        """Minimal fake without set_setting."""

    from fastapi import FastAPI
    from app.api.system_api import router as system_router

    app = FastAPI()
    app.include_router(system_router, prefix="/api")
    app.state.alerts = FakeAlerts()
    app.state.repo = MinimalRepo()

    with TestClient(app) as client:
        r = client.post("/api/alerts/mute", json={"muted": True})
        assert r.status_code == 200
        assert r.json() == {"muted": True}
        assert app.state.alerts.is_muted() is True
