"""Unit tests for alert sound generation, dispatcher routing, Discord embeds, and dashboard JS."""

from __future__ import annotations

import asyncio
import json
import struct
import subprocess
import time
import wave
from pathlib import Path

import httpx
import pytest

from app.alerts.dispatcher import TIER_COLORS, AlertDispatcher
from app.alerts.sound_gen import CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH, ensure_sounds
from app.schemas import AlertDispatcherProtocol, ScoredHit


def _make_hit(tier: int, **overrides) -> ScoredHit:
    base = {
        "listing_id": "lst_001",
        "search_id": "srch_abc",
        "item_name": "Alpha's Howl",
        "base_type": "Sinner Tricorne",
        "listed_raw": "20 exalted",
        "listed_exalt": 20.0,
        "pareto_floor_exalt": 40.0,
        "model_floor_exalt": 38.0,
        "effective_floor_exalt": 38.0,
        "discount_pct": 0.474,
        "abs_savings_exalt": 18.0,
        "roll_top_pct": 2.5,
        "tier": tier,
        "mode": "dual",
        "bucket_key": "unique|corrupted=0|sockets=1",
        "bucket_fallback": False,
        "received_at": "2026-12-26T02:00:00Z",
        "new_market_high_roll": False,
        "comparable_ids": ["cmp_1", "cmp_2"],
        "fx_status": "ok",
        "alert_dispatched": False,
    }
    base.update(overrides)
    return ScoredHit(**base)


def test_ensure_sounds_generates_valid_wavs(tmp_path: Path) -> None:
    paths = ensure_sounds(tmp_path)
    assert set(paths.keys()) == {1, 2, 3}

    expected_ms = {1: 180.0, 2: 320.0, 3: 650.0}
    for tier, ms in expected_ms.items():
        wav_path = paths[tier]
        assert wav_path.name == f"tier{tier}.wav"
        assert wav_path.exists()

        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getnchannels() == CHANNELS
            assert wf.getsampwidth() == SAMPLE_WIDTH
            assert wf.getframerate() == SAMPLE_RATE
            frames = wf.getnframes()
            duration_ms = (frames / SAMPLE_RATE) * 1000.0
            assert duration_ms == pytest.approx(ms, abs=1.0)

            raw = wf.readframes(frames)
            samples = struct.unpack(f"<{frames}h", raw)
            peak = max(abs(s) for s in samples)
            assert peak > 1000, f"tier{tier}.wav appears silent (peak={peak})"


def test_ensure_sounds_preserves_existing_custom_file(tmp_path: Path) -> None:
    custom_path = tmp_path / "tier2.wav"
    sentinel = b"CUSTOM_USER_WAV_BYTES_DO_NOT_OVERWRITE"
    custom_path.write_bytes(sentinel)

    paths = ensure_sounds(tmp_path)
    assert paths[2] == custom_path
    assert custom_path.read_bytes() == sentinel
    assert paths[1].exists()
    assert paths[3].exists()


def test_dispatcher_implements_protocol(tmp_path: Path) -> None:
    dispatcher = AlertDispatcher(sounds_dir=tmp_path, webhook_url="", audio_player=lambda p, t: None)
    assert isinstance(dispatcher, AlertDispatcherProtocol)


def test_tier_routing_and_suppression(tmp_path: Path) -> None:
    played: list[tuple[str, int]] = []
    dispatcher = AlertDispatcher(
        sounds_dir=tmp_path,
        webhook_url="",
        audio_player=lambda p, t: played.append((p.name, t)),
    )

    assert asyncio.run(dispatcher.dispatch(_make_hit(0))) is False
    assert played == []

    for tier in (1, 2, 3):
        result = asyncio.run(dispatcher.dispatch(_make_hit(tier)))
        assert result is True

    assert played == [
        ("tier1.wav", 1),
        ("tier2.wav", 2),
        ("tier3.wav", 3),
    ]

    # Out-of-range high tier clamps to tier3.wav
    assert asyncio.run(dispatcher.dispatch(_make_hit(9))) is True
    assert played[-1] == ("tier3.wav", 3)


def test_mute_suppresses_dispatch_but_not_test_alert(tmp_path: Path) -> None:
    played: list[tuple[str, int]] = []
    captured_posts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_posts.append(request)
        return httpx.Response(204)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            dispatcher = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url="https://discord.example/api/webhooks/1/abc",
                audio_player=lambda p, t: played.append((p.name, t)),
                http_client=client,
            )
            assert dispatcher.is_muted() is False
            dispatcher.set_muted(True)
            assert dispatcher.is_muted() is True

            assert await dispatcher.dispatch(_make_hit(3)) is False
            assert played == []
            assert captured_posts == []

            resp = await dispatcher.test_alert(2)
            assert resp.dispatched is True
            assert resp.sound == "tier2.wav"
            assert played == [("tier2.wav", 2)]
            assert captured_posts == []

            dispatcher.set_muted(False)
            assert dispatcher.is_muted() is False
            assert await dispatcher.dispatch(_make_hit(1)) is True
            await dispatcher.flush()
            await dispatcher.aclose()
            assert not client.is_closed
            assert len(played) == 2
            assert len(captured_posts) == 1

    asyncio.run(run())


def test_discord_payload_colors_and_http_post(tmp_path: Path) -> None:
    assert TIER_COLORS == {1: 0x3B82F6, 2: 0xF59E0B, 3: 0xEF4444}

    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(204)

    trade_url = "https://www.pathofexile.com/trade2/search/poe2/Conquerors/srch_abc"

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            dispatcher = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url="https://discord.example/api/webhooks/2/xyz",
                audio_player=lambda p, t: None,
                http_client=client,
            )
            for tier, expected_color in ((1, 0x3B82F6), (2, 0xF59E0B), (3, 0xEF4444)):
                hit = _make_hit(
                    tier,
                    bucket_fallback=(tier == 2),
                    new_market_high_roll=(tier == 3),
                )
                assert await dispatcher.dispatch(hit, search_url=trade_url) is True
                await dispatcher.flush()

                embed = sent_payloads[-1]["embeds"][0]
                assert embed["color"] == expected_color
                assert embed["url"] == trade_url
                assert "Alpha's Howl" in embed["title"]
                assert trade_url in embed["description"]

                fields = {f["name"]: f["value"] for f in embed["fields"]}
                assert "20 exalted" in fields["Listed"]
                assert "20.0 ex" in fields["Listed"]
                assert fields["Consensus Floor"] == "38.0 ex"
                assert fields["Discount"] == "47.4%"
                assert fields["Savings"] == "18.0 ex"
                assert fields["Roll Top %"] == "Top 2.5%"
                assert "dual" in fields["Mode"]
                assert "unique|corrupted=0|sockets=1" in fields["Bucket Key"]
                if tier == 2:
                    assert "fallback" in fields["Bucket Key"]
                if tier == 3:
                    assert "New Market High Roll" in embed["description"]

            await dispatcher.aclose()
            assert not client.is_closed

    asyncio.run(run())


def test_non_blocking_webhook_dispatch_and_v11_fields(tmp_path: Path) -> None:
    sent_payloads: list[dict] = []

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.25)
        sent_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(204)

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
            dispatcher = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url="https://discord.example/api/webhooks/slow",
                audio_player=lambda p, t: None,
                http_client=client,
            )
            hit = _make_hit(
                2,
                model_median_exalt=50.0,
                spread_ratio=0.24,
                snr_sigma=2.35,
            )

            t0 = time.perf_counter()
            dispatched = await dispatcher.dispatch(hit)
            elapsed = time.perf_counter() - t0

            assert dispatched is True
            assert elapsed < 0.05, f"dispatch() blocked for {elapsed:.3f}s"
            assert sent_payloads == []

            await dispatcher.flush()
            await dispatcher.aclose()
            assert not client.is_closed

            assert len(sent_payloads) == 1
            fields = {f["name"]: f["value"] for f in sent_payloads[0]["embeds"][0]["fields"]}
            assert fields["Fair Value (P50)"] == "50.0 ex"
            assert fields["Spread"] == "24.0%"
            assert fields["SNR"] == "2.35σ"

    asyncio.run(run())


def test_owned_client_lazily_created_and_closed(tmp_path: Path) -> None:
    async def run() -> None:
        dispatcher = AlertDispatcher(
            sounds_dir=tmp_path,
            webhook_url="https://discord.example/api/webhooks/lazy",
            audio_player=lambda p, t: None,
        )
        assert dispatcher._http_client is None
        assert dispatcher._owns_client is True
        client = dispatcher._get_http_client()
        assert client is dispatcher._get_http_client()
        assert not client.is_closed
        await dispatcher.aclose()
        assert client.is_closed
        assert dispatcher._http_client is None

    asyncio.run(run())


def test_webhook_failure_does_not_raise(tmp_path: Path) -> None:
    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream boom")

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as client:
            dispatcher = AlertDispatcher(
                sounds_dir=tmp_path,
                webhook_url="https://discord.example/api/webhooks/fail",
                audio_player=lambda p, t: None,
                http_client=client,
            )
            assert await dispatcher.dispatch(_make_hit(3)) is True
            await dispatcher.flush()
            await dispatcher.aclose()
            assert not client.is_closed

    asyncio.run(run())


def test_webhook_url_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/from-env")
    dispatcher = AlertDispatcher(sounds_dir=tmp_path, audio_player=lambda p, t: None)
    assert dispatcher.webhook_url == "https://discord.example/from-env"


def test_app_js_syntax_check() -> None:
    app_js = Path(__file__).resolve().parents[2] / "backend" / "app" / "static" / "app.js"
    assert app_js.exists()
    proc = subprocess.run(["node", "--check", str(app_js)], capture_output=True, text=True)
    assert proc.returncode == 0, f"node --check failed:\n{proc.stderr}"


def test_discord_payload_v12_optional_fields() -> None:
    hit_with = _make_hit(
        3,
        deal_score=87.6,
        exalt_per_10k_gold=42.34,
        weighted_roll_top_pct=1.84,
    )
    payload_with = AlertDispatcher.build_discord_payload(hit_with)
    fields_with = payload_with["embeds"][0]["fields"]
    field_map_with = {f["name"]: f["value"] for f in fields_with}

    assert field_map_with["Deal Score"] == "88/100"
    assert field_map_with["Ex / 10k Gold"] == "42.3 ex"
    assert field_map_with["Weighted Roll"] == "Top 1.8%"
    assert fields_with[-1]["name"] == "Bucket Key"

    hit_without = _make_hit(
        1,
        deal_score=None,
        exalt_per_10k_gold=None,
        weighted_roll_top_pct=None,
    )
    payload_without = AlertDispatcher.build_discord_payload(hit_without)
    field_map_without = {f["name"]: f["value"] for f in payload_without["embeds"][0]["fields"]}

    assert "Deal Score" not in field_map_without
    assert "Ex / 10k Gold" not in field_map_without
    assert "Weighted Roll" not in field_map_without
