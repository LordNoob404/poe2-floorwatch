"""Pure-Python WAV sound generator for poe2-floorwatch tier alerts."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import Callable

SAMPLE_RATE = 44100
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16-bit signed PCM

DEFAULT_SOUNDS_DIR = Path(__file__).resolve().parent / "sounds"


def _tone_samples(
    frequency_hz: float,
    num_samples: int,
    amplitude: float = 0.5,
    fade_in_ms: float = 8.0,
    fade_out_ms: float = 20.0,
    harmonic_ratio: float = 0.0,
    sample_rate: int = SAMPLE_RATE,
) -> list[float]:
    """Generate a sine tone with smooth cosine/linear fade-in and fade-out."""
    if num_samples <= 0:
        return []

    fade_in = min(int(sample_rate * fade_in_ms / 1000.0), num_samples // 2)
    fade_out = min(int(sample_rate * fade_out_ms / 1000.0), num_samples - fade_in)

    out: list[float] = []
    two_pi_f = 2.0 * math.pi * frequency_hz / sample_rate
    two_pi_2f = 2.0 * two_pi_f

    for i in range(num_samples):
        env = 1.0
        if fade_in > 0 and i < fade_in:
            env = 0.5 * (1.0 - math.cos(math.pi * i / fade_in))
        elif fade_out > 0 and i >= num_samples - fade_out:
            rem = num_samples - 1 - i
            env = 0.5 * (1.0 - math.cos(math.pi * rem / max(fade_out, 1)))

        val = math.sin(two_pi_f * i)
        if harmonic_ratio > 0.0:
            val = (val + harmonic_ratio * math.sin(two_pi_2f * i)) / (1.0 + harmonic_ratio)
        out.append(amplitude * env * val)

    return out


def _generate_tier1(sample_rate: int = SAMPLE_RATE) -> list[float]:
    """Soft single sine ping: 660 Hz, 180 ms."""
    total = int(sample_rate * 0.180)
    return _tone_samples(
        frequency_hz=660.0,
        num_samples=total,
        amplitude=0.45,
        fade_in_ms=10.0,
        fade_out_ms=95.0,
        sample_rate=sample_rate,
    )


def _generate_tier2(sample_rate: int = SAMPLE_RATE) -> list[float]:
    """Rising two-tone chime: 587 Hz -> 880 Hz, 320 ms."""
    total = int(sample_rate * 0.320)
    first = total // 2
    second = total - first
    part1 = _tone_samples(
        frequency_hz=587.0,
        num_samples=first,
        amplitude=0.52,
        fade_in_ms=8.0,
        fade_out_ms=35.0,
        harmonic_ratio=0.12,
        sample_rate=sample_rate,
    )
    part2 = _tone_samples(
        frequency_hz=880.0,
        num_samples=second,
        amplitude=0.58,
        fade_in_ms=6.0,
        fade_out_ms=80.0,
        harmonic_ratio=0.12,
        sample_rate=sample_rate,
    )
    return part1 + part2


def _generate_tier3(sample_rate: int = SAMPLE_RATE) -> list[float]:
    """Urgent three-note arpeggio: 659 Hz -> 880 Hz -> 1175 Hz repeated once, 650 ms."""
    total = int(sample_rate * 0.650)
    notes = [659.0, 880.0, 1175.0, 659.0, 880.0, 1175.0]
    base_len = total // len(notes)
    remainder = total - base_len * len(notes)

    samples: list[float] = []
    for idx, freq in enumerate(notes):
        note_len = base_len + (1 if idx < remainder else 0)
        is_last = idx == len(notes) - 1
        samples.extend(
            _tone_samples(
                frequency_hz=freq,
                num_samples=note_len,
                amplitude=0.65 if is_last else 0.60,
                fade_in_ms=5.0,
                fade_out_ms=55.0 if is_last else 25.0,
                harmonic_ratio=0.18,
                sample_rate=sample_rate,
            )
        )
    return samples


_GENERATORS: dict[int, Callable[[int], list[float]]] = {
    1: _generate_tier1,
    2: _generate_tier2,
    3: _generate_tier3,
}


def _write_wav(path: Path, samples: list[float], sample_rate: int = SAMPLE_RATE) -> None:
    """Write normalized float samples [-1.0, 1.0] to a 16-bit mono PCM WAV file."""
    pcm = bytearray(len(samples) * SAMPLE_WIDTH)
    offset = 0
    for sample in samples:
        clamped = max(-1.0, min(1.0, sample))
        struct.pack_into("<h", pcm, offset, int(round(clamped * 32767.0)))
        offset += SAMPLE_WIDTH

    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(CHANNELS)
        wav_file.setsampwidth(SAMPLE_WIDTH)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm)


def ensure_sounds(sounds_dir: Path | str | None = None) -> dict[int, Path]:
    """Ensure tier1.wav, tier2.wav, and tier3.wav exist without overwriting custom files."""
    target_dir = Path(sounds_dir) if sounds_dir is not None else DEFAULT_SOUNDS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    paths: dict[int, Path] = {}
    for tier, generator in _GENERATORS.items():
        wav_path = target_dir / f"tier{tier}.wav"
        if not wav_path.exists():
            _write_wav(wav_path, generator(SAMPLE_RATE), SAMPLE_RATE)
        paths[tier] = wav_path

    return paths
