"""Offline TTS adapter: deterministic quiet tone, no network, no cost.

It exists so the whole M2 pipeline (voice assignment, per-shot audio, timing,
storage, bookkeeping) is testable.  It is **not** speech.  A real vendor adapter
is a later step and must be added only after checking the vendor's own docs.
"""

from __future__ import annotations

import math
import struct

from app.providers.tts.base import TTSError, TTSResult, Voice
from app.providers.tts.wav import make_wav

SAMPLE_RATE = 16000
SECONDS_PER_CHAR = 0.28
MIN_SECONDS = 0.8
_VOICES = [
    Voice("mock_female_1", "Mock 女声 1"),
    Voice("mock_male_1", "Mock 男声 1"),
    Voice("mock_female_2", "Mock 女声 2"),
    Voice("mock_male_2", "Mock 男声 2"),
]
_PITCH = {
    "mock_female_1": 330.0,
    "mock_male_1": 165.0,
    "mock_female_2": 262.0,
    "mock_male_2": 196.0,
}


class MockTTSProvider:
    name = "mock"
    model = "mock-tone-v1"

    def list_voices(self) -> list[Voice]:
        return list(_VOICES)

    @property
    def narrator_voice(self) -> str:
        return "mock_male_2"

    def synthesize(self, text: str, voice_id: str, *, emotion: str | None = None) -> TTSResult:
        if voice_id not in _PITCH:
            raise TTSError(f"未知的音色：{voice_id}")
        chars = len("".join(text.split()))
        if chars == 0:
            raise TTSError("文本为空，无法合成")
        frames_count = round(max(MIN_SECONDS, chars * SECONDS_PER_CHAR) * SAMPLE_RATE)
        pitch = _PITCH[voice_id]
        frames = b"".join(
            struct.pack("<h", int(2000 * math.sin(2 * math.pi * pitch * i / SAMPLE_RATE)))
            for i in range(frames_count)
        )
        return TTSResult(
            audio=make_wav(frames, sample_rate=SAMPLE_RATE),
            duration_sec=round(frames_count / SAMPLE_RATE, 3),
            chars=chars,
            cost_usd=0.0,
        )


def build_tts_provider(
    name: str,
    *,
    gptsovits_base_url: str = "http://127.0.0.1:9880",
    gptsovits_voices_json: str | None = None,
    gptsovits_default_text_lang: str = "zh",
    gptsovits_timeout_sec: int = 120,
):
    """Select an adapter by the ``TTS_PROVIDER`` setting."""
    normalized = name.strip().lower()
    if normalized == "mock":
        return MockTTSProvider()
    if normalized == "edge":
        from app.providers.tts.edge import EdgeTTSProvider

        return EdgeTTSProvider()
    if normalized == "gptsovits":
        from app.providers.tts.gptsovits import GPTSoVitsTTSProvider, load_voice_profiles

        profiles = load_voice_profiles(
            gptsovits_voices_json, default_text_lang=gptsovits_default_text_lang
        )
        return GPTSoVitsTTSProvider(
            base_url=gptsovits_base_url,
            profiles=profiles,
            timeout_sec=float(gptsovits_timeout_sec),
        )
    raise ValueError(f"不支持的 TTS_PROVIDER：{name}（可选 mock / edge / gptsovits）")


__all__ = ["MockTTSProvider", "build_tts_provider"]
