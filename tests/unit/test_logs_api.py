"""Unit tests for logging scrubbing, LogBus, app_logs SQLite repo, and /api/logs."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import SSEEventBus, router as api_router
from app.db.repository import Repository
from app.logging_bus import LogBus, PythonLogHandler, scrub_meta, scrub_sensitive_text
from app.main import create_app
from app.schemas import LogEntry


def _make_bare_app() -> FastAPI:
    app = FastAPI()
    app.include_router(api_router)
    app.state.sse_bus = SSEEventBus()
    return app


def test_scrub_sensitive_text_redacts_secrets_and_discriminators() -> None:
    samples = [
        ("hideout_token=abcXYZ999&foo=1", "abcXYZ999"),
        ('{"whisper_token": "whisp_secret_42", "ok": true}', "whisp_secret_42"),
        ("POESESSID=deadbeefcafebabe", "deadbeefcafebabe"),
        ("AMO_JWT_SECRET=superjwtsecretvalue", "superjwtsecretvalue"),
        ("AMO_JWT_ISSUER=issuer-99999", "issuer-99999"),
        ("AMO_JWT_eyJhbGciOiJIUzI1NiJ9.payload", "eyJhbGciOiJIUzI1NiJ9"),
        ("Authorization: Bearer eyJabc.def.ghi", "eyJabc.def.ghi"),
        ("JWT tok_raw_777", "tok_raw_777"),
        ("Cookie: POESESSID=sess123; cf_clearance=clr456", "sess123"),
        ("Cookie: POESESSID=sess123; cf_clearance=clr456", "clr456"),
        ("whisper sent to Player#1234", "1234"),
    ]
    for raw, secret in samples:
        scrubbed = scrub_sensitive_text(raw)
        assert secret not in scrubbed, f"Secret {secret!r} leaked in {scrubbed!r}"
        assert "[REDACTED]" in scrubbed


def test_scrub_meta_recursive_keys_and_values() -> None:
    raw = {
        "hideout_token": "ht-1",
        "whisper_msg": "hi",
        "nested": {
            "account_name": "Exile#1234",
            "authHeader": "Bearer topsecret",
            "cookie": "POESESSID=abc",
            "AMO_JWT_TOKEN": "jwt-val",
            "note": "contact Bob#5678 with Bearer hidden_tok",
        },
        "items": [{"secret_key": "s1", "label": "ok Player#9999"}],
        "count": 3,
        "flag": True,
    }
    cleaned = scrub_meta(raw)
    assert cleaned["hideout_token"] == "[REDACTED]"
    assert cleaned["whisper_msg"] == "[REDACTED]"
    assert cleaned["nested"]["account_name"] == "[REDACTED]"
    assert cleaned["nested"]["authHeader"] == "[REDACTED]"
    assert cleaned["nested"]["cookie"] == "[REDACTED]"
    assert cleaned["nested"]["AMO_JWT_TOKEN"] == "[REDACTED]"
    assert "5678" not in cleaned["nested"]["note"]
    assert "hidden_tok" not in cleaned["nested"]["note"]
    assert cleaned["items"][0]["secret_key"] == "[REDACTED]"
    assert "9999" not in cleaned["items"][0]["label"]
    assert cleaned["count"] == 3
    assert cleaned["flag"] is True


def test_ring_buffer_maxlen_and_filters() -> None:
    bus = LogBus(repo=None, sse_bus=None, max_buffer=500)
    for i in range(550):
        level = "warning" if i % 10 == 0 else "info"
        scope = "fx" if i % 2 == 0 else "ml"
        bus.record(level=level, scope=scope, message=f"msg-{i}")

    all_entries = bus.list_entries(limit=500)
    assert len(all_entries) == 500
    assert all_entries[0].message == "msg-549"
    assert all_entries[-1].message == "msg-50"

    warn_fx = bus.list_entries(level="warn", scope="fx", limit=50)
    assert warn_fx
    assert all(e.level == "warn" and e.scope == "fx" for e in warn_fx)
    assert bus.clear() == 500
    assert bus.list_entries(limit=10) == []


def test_repo_app_logs_pruning_and_clear(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "logs.db")
    try:
        entries = [
            {
                "ts": f"2026-12-26T00:00:{i:02d}Z",
                "level": "WARNING" if i % 2 == 0 else "info",
                "scope": "fx" if i < 5 else "alerts",
                "search_id": "s1",
                "message": f"entry-{i}",
                "meta": {"idx": i},
            }
            for i in range(10)
        ]
        inserted = repo.insert_app_logs(entries, max_rows=5)
        assert inserted == 10

        rows = repo.list_app_logs(limit=20)
        assert [r["message"] for r in rows] == [f"entry-{i}" for i in range(9, 4, -1)]
        assert rows[0]["meta"] == {"idx": 9}

        warn_rows = repo.list_app_logs(level="warn", limit=20)
        assert [r["message"] for r in warn_rows] == ["entry-8", "entry-6"]
        assert all(r["level"] == "warn" for r in warn_rows)

        alerts_rows = repo.list_app_logs(scope="alerts", limit=20)
        assert len(alerts_rows) == 5

        deleted = repo.clear_app_logs()
        assert deleted == 5
        assert repo.list_app_logs(limit=10) == []
    finally:
        repo.close()


def test_logs_api_roundtrip_filters_sse_and_clamping(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "api.db", models_dir=tmp_path / "models", enable_startup_fx_refresh=False)
    with TestClient(app) as client:
        sse_bus: SSEEventBus = app.state.sse_bus
        queue = sse_bus.subscribe()
        try:
            payload = {
                "entries": [
                    {
                        "ts": "2026-12-26T01:00:00Z",
                        "level": "warning",
                        "scope": "fx",
                        "search_id": "abc",
                        "message": "rate fetch POESESSID=topsecret Player#4321",
                        "meta": {"account_name": "Seller#4321", "attempt": 2},
                    },
                    {
                        "ts": "2026-12-26T01:00:01Z",
                        "level": "error",
                        "scope": "extension",
                        "search_id": "abc",
                        "message": "Bearer tok999 failed",
                        "meta": {"hideout_token": "ht999"},
                    },
                    {
                        "ts": "2026-12-26T01:00:02Z",
                        "level": "info",
                        "scope": "fx",
                        "message": "refresh complete",
                    },
                ]
            }
            resp = client.post("/api/logs", json=payload)
            assert resp.status_code == 200
            assert resp.json() == {"accepted": 3}

            emitted: list[dict[str, Any]] = []
            while not queue.empty():
                emitted.append(queue.get_nowait())
            assert len(emitted) == 3
            assert all(evt["event"] == "log_event" for evt in emitted)
            assert "topsecret" not in emitted[0]["data"]["message"]
            assert "4321" not in emitted[0]["data"]["message"]
            assert emitted[0]["data"]["meta"]["account_name"] == "[REDACTED]"
            assert emitted[0]["data"]["level"] == "warn"
            assert "tok999" not in emitted[1]["data"]["message"]
            assert emitted[1]["data"]["meta"]["hideout_token"] == "[REDACTED]"

            all_resp = client.get("/api/logs")
            assert all_resp.status_code == 200
            body = all_resp.json()
            assert body["sse_subscribers"] == 1
            assert body["total"] == 3
            assert [e["scope"] for e in body["entries"]] == ["fx", "extension", "fx"]

            filtered = client.get("/api/logs", params={"level": "warn", "scope": "fx", "limit": 10})
            assert filtered.status_code == 200
            f_body = filtered.json()
            assert f_body["total"] == 1
            assert f_body["entries"][0]["level"] == "warn"

            clamped_low = client.get("/api/logs", params={"limit": 0})
            assert clamped_low.status_code == 200
            assert len(clamped_low.json()["entries"]) == 1

            clamped_high = client.get("/api/logs", params={"limit": 999})
            assert clamped_high.status_code == 200
            assert len(clamped_high.json()["entries"]) == 3

            cleared = client.delete("/api/logs")
            assert cleared.status_code == 200
            assert cleared.json() == {"deleted": 3}
            assert client.get("/api/logs").json()["total"] == 0
        finally:
            sse_bus.unsubscribe(queue)


def test_bare_app_lazy_init_log_bus() -> None:
    app = _make_bare_app()
    assert not hasattr(app.state, "log_bus")
    with TestClient(app) as client:
        post_resp = client.post(
            "/api/logs",
            json={"entries": [{"ts": "2026-12-26T02:00:00Z", "level": "info", "scope": "ui", "message": "hello"}]},
        )
        assert post_resp.status_code == 200
        assert post_resp.json() == {"accepted": 1}
        assert hasattr(app.state, "log_bus")

        get_resp = client.get("/api/logs")
        assert get_resp.status_code == 200
        assert get_resp.json()["total"] == 1
        assert client.delete("/api/logs").json() == {"deleted": 1}


def test_python_log_handler_forwarding_persistence_and_cleanup(tmp_path: Path) -> None:
    fw_logger = logging.getLogger("floorwatch")
    app_logger = logging.getLogger("app")
    before_fw = list(fw_logger.handlers)
    before_app = list(app_logger.handlers)

    app = create_app(db_path=tmp_path / "handler.db", models_dir=tmp_path / "models", enable_startup_fx_refresh=False)
    with TestClient(app) as client:
        logging.getLogger("floorwatch.fx").info("fx loaded POESESSID=abc123")
        logging.getLogger("floorwatch.debugnoise").info("noisy info only")
        logging.getLogger("app.api.watchlists").warning("slow query Player#8888")
        logging.getLogger("other.library").error("ignored external logger")

        persisted = client.get("/api/logs", params={"limit": 50}).json()["entries"]
        scopes = [e["scope"] for e in persisted]
        assert "fx" in scopes
        assert "api.watchlists" in scopes
        assert "debugnoise" not in scopes
        assert "other.library" not in scopes
        assert all("abc123" not in e["message"] and "8888" not in e["message"] for e in persisted)

        # Noisy INFO should still live in ring buffer.
        buf_msgs = [e.message for e in app.state.log_bus._buffer]
        assert "noisy info only" in buf_msgs

    assert list(fw_logger.handlers) == before_fw
    assert list(app_logger.handlers) == before_app


def test_python_log_handler_recursion_guard_and_fault_tolerance() -> None:
    class ExplodingRepo:
        def insert_app_logs(self, entries: list[dict[str, Any]], max_rows: int = 2000) -> int:
            logging.getLogger("floorwatch.fx").error("recursive log inside persist")
            raise RuntimeError("disk full")

    bus = LogBus(repo=ExplodingRepo(), sse_bus=None)
    handler = PythonLogHandler(bus)
    target = logging.getLogger("floorwatch.test_recursion")
    target.addHandler(handler)
    target.setLevel(logging.INFO)
    try:
        target.warning("trigger recursion")
        entries = bus.list_entries(limit=10)
        assert [e.message for e in entries] == ["trigger recursion"]
    finally:
        target.removeHandler(handler)
        target.setLevel(logging.NOTSET)


def test_log_bus_record_many_empty_and_sse_error_safety() -> None:
    class BrokenSSE:
        def publish(self, event_type: str, data: dict[str, Any]) -> None:
            raise RuntimeError("sse down")

    bus = LogBus(repo=None, sse_bus=BrokenSSE())
    assert bus.record_many([]) == []
    entry = bus.record("info", "fx", "safe after sse fail")
    assert isinstance(entry, LogEntry)
    assert bus.list_entries()[0].message == "safe after sse fail"
