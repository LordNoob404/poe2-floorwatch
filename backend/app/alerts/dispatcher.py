"""Audio and Discord webhook alert dispatcher for poe2-floorwatch."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, Callable

import httpx

from app.alerts.sound_gen import ensure_sounds
from app.schemas import AlertDispatcherProtocol, AlertTestResponse, ScoredHit

logger = logging.getLogger(__name__)

TIER_COLORS: dict[int, int] = {
    1: 0x3B82F6,  # Blue
    2: 0xF59E0B,  # Amber
    3: 0xEF4444,  # Red
}


def _clamp_tier(tier: int) -> int:
    """Clamp tier integer to [1, 3]."""
    return min(max(int(tier), 1), 3)


def _fmt_exalt(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value:.1f} ex"


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "N/A"
    return f"{value * 100.0:.1f}%"


def _parse_retry_after(
    response: httpx.Response,
    default_delay: float,
    max_delay: float,
) -> float:
    """Extract a retry delay in seconds from Discord 429 JSON or Retry-After header."""
    delay: float | None = None
    try:
        body = response.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            candidate = float(body["retry_after"])
            if math.isfinite(candidate):
                delay = candidate
    except (TypeError, ValueError):
        delay = None

    if delay is None:
        header = response.headers.get("Retry-After")
        if header is not None:
            try:
                candidate = float(header.strip())
                if math.isfinite(candidate):
                    delay = candidate
            except (TypeError, ValueError):
                delay = None

    if delay is None:
        delay = default_delay
    return max(0.2, min(max_delay, delay))


class AlertDispatcher(AlertDispatcherProtocol):
    """Dispatches local WAV chime alerts and optional Discord webhook embeds."""

    def __init__(
        self,
        sounds_dir: Path | str | None = None,
        webhook_url: str | None = None,
        audio_player: Callable[[Path, int], Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        muted: bool = False,
        max_retries: int = 3,
        max_retry_delay: float = 30.0,
        retry_sleep: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        self.sounds_dir: Path | None = Path(sounds_dir) if sounds_dir is not None else None
        raw_webhook = os.getenv("DISCORD_WEBHOOK_URL") if webhook_url is None else webhook_url
        self.webhook_url: str | None = (
            raw_webhook.strip() if raw_webhook and raw_webhook.strip() else None
        )
        self._audio_player = audio_player
        self._http_client: httpx.AsyncClient | None = http_client
        self._owns_client: bool = http_client is None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._muted = bool(muted)
        self._max_retries = max(0, int(max_retries))
        self._max_retry_delay = max(0.2, float(max_retry_delay))
        self._retry_sleep: Callable[[float], Awaitable[Any]] = (
            retry_sleep if retry_sleep is not None else asyncio.sleep
        )
        self.sound_paths: dict[int, Path] = ensure_sounds(self.sounds_dir)

    def _play_sound(self, tier: int) -> Path:
        clamped = _clamp_tier(tier)
        wav_path = self.sound_paths.get(clamped)
        if wav_path is None or not wav_path.exists():
            self.sound_paths = ensure_sounds(self.sounds_dir)
            wav_path = self.sound_paths[clamped]

        if self._audio_player is not None:
            try:
                self._audio_player(wav_path, clamped)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Injected audio player failed for tier %d: %s", clamped, exc)
            return wav_path

        try:
            if sys.platform == "win32":
                import winsound

                winsound.PlaySound(
                    str(wav_path),
                    winsound.SND_FILENAME | winsound.SND_ASYNC,
                )
            elif sys.platform == "darwin":
                player = shutil.which("afplay")
                if player:
                    subprocess.Popen(
                        [player, str(wav_path)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    logger.info("No afplay binary found; skipping audio for %s", wav_path.name)
            else:
                player = shutil.which("aplay")
                if player:
                    subprocess.Popen(
                        [player, "-q", str(wav_path)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    logger.info("No aplay binary found; skipping audio for %s", wav_path.name)
        except Exception as exc:
            logger.warning("Audio playback failed for %s: %s", wav_path, exc)

        return wav_path

    @staticmethod
    def build_discord_payload(hit: ScoredHit, search_url: str | None = None) -> dict[str, Any]:
        """Build a Discord webhook embed payload for a scored deal hit."""
        clamped = _clamp_tier(hit.tier)
        color = TIER_COLORS.get(clamped, TIER_COLORS[1])

        listed_str = hit.listed_raw
        if hit.listed_exalt is not None:
            listed_str = f"{hit.listed_raw} ({hit.listed_exalt:.1f} ex)"

        roll_str = f"Top {hit.roll_top_pct:.1f}%" if hit.roll_top_pct is not None else "N/A"
        bucket_str = f"`{hit.bucket_key}`"
        if hit.bucket_fallback:
            bucket_str += " (fallback)"

        description_parts: list[str] = []
        if hit.base_type and hit.base_type != hit.item_name:
            description_parts.append(hit.base_type)
        if hit.new_market_high_roll:
            description_parts.append("**New Market High Roll**")
        if search_url:
            description_parts.append(f"[Open Trade Search]({search_url})")

        fields: list[dict[str, Any]] = [
            {"name": "Listed", "value": listed_str, "inline": True},
            {
                "name": "Consensus Floor",
                "value": _fmt_exalt(hit.effective_floor_exalt),
                "inline": True,
            },
            {"name": "Discount", "value": _fmt_pct(hit.discount_pct), "inline": True},
            {"name": "Savings", "value": _fmt_exalt(hit.abs_savings_exalt), "inline": True},
            {"name": "Roll Top %", "value": roll_str, "inline": True},
            {"name": "Mode", "value": f"`{hit.mode}`", "inline": True},
        ]
        if hit.model_median_exalt is not None:
            fields.append(
                {
                    "name": "Fair Value (P50)",
                    "value": _fmt_exalt(hit.model_median_exalt),
                    "inline": True,
                }
            )
        if hit.spread_ratio is not None:
            fields.append(
                {
                    "name": "Spread",
                    "value": _fmt_pct(hit.spread_ratio),
                    "inline": True,
                }
            )
        if hit.snr_sigma is not None:
            fields.append(
                {
                    "name": "SNR",
                    "value": f"{hit.snr_sigma:.2f}σ",
                    "inline": True,
                }
            )
        if hit.deal_score is not None:
            fields.append(
                {
                    "name": "Deal Score",
                    "value": f"{hit.deal_score:.0f}/100",
                    "inline": True,
                }
            )
        if hit.exalt_per_10k_gold is not None:
            fields.append(
                {
                    "name": "Ex / 10k Gold",
                    "value": f"{hit.exalt_per_10k_gold:.1f} ex",
                    "inline": True,
                }
            )
        if hit.weighted_roll_top_pct is not None:
            fields.append(
                {
                    "name": "Weighted Roll",
                    "value": f"Top {hit.weighted_roll_top_pct:.1f}%",
                    "inline": True,
                }
            )
        fields.append({"name": "Bucket Key", "value": bucket_str, "inline": False})

        embed: dict[str, Any] = {
            "title": f"[Tier {hit.tier}] {hit.item_name}",
            "color": color,
            "fields": fields,
            "footer": {"text": f"poe2-floorwatch • {hit.search_id} • {hit.listing_id}"},
        }
        if description_parts:
            embed["description"] = " • ".join(description_parts)
        if search_url:
            embed["url"] = search_url
        if hit.received_at:
            embed["timestamp"] = hit.received_at

        return {"embeds": [embed]}

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=5.0)
            self._owns_client = True
        return self._http_client

    async def _post_webhook(self, payload: dict[str, Any]) -> bool:
        if not self.webhook_url:
            return False

        client = self._get_http_client()
        max_attempts = self._max_retries + 1
        for attempt in range(max_attempts):
            backoff = min(self._max_retry_delay, 0.5 * (2**attempt))
            try:
                response = await client.post(
                    self.webhook_url,
                    json=payload,
                    timeout=5.0,
                )
            except httpx.TransportError as exc:
                err_name = type(exc).__name__
                if attempt >= self._max_retries:
                    logger.warning(
                        "Discord webhook delivery failed after %d attempt(s) (%s)",
                        attempt + 1,
                        err_name,
                    )
                    return False
                logger.warning(
                    "Discord webhook transport error (%s) on attempt %d/%d; retrying in %.2fs",
                    err_name,
                    attempt + 1,
                    max_attempts,
                    backoff,
                )
                await self._retry_sleep(backoff)
                continue
            except Exception as exc:
                logger.warning(
                    "Discord webhook delivery aborted (%s) on attempt %d/%d",
                    type(exc).__name__,
                    attempt + 1,
                    max_attempts,
                )
                return False

            status = response.status_code
            if 200 <= status < 300:
                return True

            if status == 429 or status >= 500:
                if attempt >= self._max_retries:
                    logger.warning(
                        "Discord webhook delivery failed with HTTP %d after %d attempt(s)",
                        status,
                        attempt + 1,
                    )
                    return False
                delay = (
                    _parse_retry_after(response, backoff, self._max_retry_delay)
                    if status == 429
                    else backoff
                )
                logger.warning(
                    "Discord webhook HTTP %d on attempt %d/%d; retrying in %.2fs",
                    status,
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                await self._retry_sleep(delay)
                continue

            logger.warning(
                "Discord webhook non-retryable HTTP %d on attempt %d/%d",
                status,
                attempt + 1,
                max_attempts,
            )
            return False

        return False

    async def dispatch(self, hit: ScoredHit, search_url: str | None = None) -> bool:
        """Play alert audio and schedule optional Discord webhook for tier >= 1 when unmuted."""
        if hit.tier <= 0 or self._muted:
            return False

        self._play_sound(hit.tier)

        if self.webhook_url:
            payload = self.build_discord_payload(hit, search_url=search_url)
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                await self._post_webhook(payload)
            else:
                task = asyncio.create_task(self._post_webhook(payload))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

        return True

    async def flush(self) -> None:
        """Await all currently tracked background webhook tasks."""
        while self._bg_tasks:
            tasks = list(self._bg_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)

    async def aclose(self) -> None:
        """Flush background webhook tasks and close the owned HTTP client, if any."""
        await self.flush()
        if self._owns_client and self._http_client is not None:
            client = self._http_client
            self._http_client = None
            await client.aclose()

    async def test_alert(self, tier: int) -> AlertTestResponse:
        """Play the requested tier sound explicitly so users can verify speakers."""
        clamped = _clamp_tier(tier)
        wav_path = self._play_sound(clamped)
        return AlertTestResponse(dispatched=True, sound=wav_path.name)

    def set_muted(self, muted: bool) -> None:
        """Enable or disable alert dispatching."""
        self._muted = bool(muted)

    def is_muted(self) -> bool:
        """Return whether alert dispatching is currently muted."""
        return self._muted
