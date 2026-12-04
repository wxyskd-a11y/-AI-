"""Unit tests for the free Microsoft Edge TTS adapter (fully offline/mocked)."""

from __future__ import annotations

import subprocess

import pytest

from app.providers.tts.base import TTSError
from app.providers.tts.edge import (
    EDGE_VOICES,
    NARRATOR_VOICE,
    OUTPUT_SAMPLE_RATE,
    EdgeTTSProvider,
    prosody_for_emotion,
    transcode_mp3_to_wav,
)
from app.providers.tts.mock import MockTTSProvider, build_tts_provider
from app.providers.tts.wav import concat_wav, make_wav


def _dummy_wav(seconds: float = 1.0, sample_rate: int = OUTPUT_SAMPLE_RATE) -> bytes:
    frames = b"\x00\x00" * round(seconds * sample_rate)
    return make_wav(frames, sample_rate=sample_rate)


@pytest.mark.parametrize(
    ("emotion", "expected"),
    [
        (None, ("+0%", "+0Hz")),
        ("", ("+0%", "+0Hz")),
        ("焦急", ("+8%", "+2Hz")),
        ("愤怒", ("+8%", "+2Hz")),
        ("冷淡", ("-8%", "-3Hz")),
        ("悲伤", ("-8%", "-3Hz")),
        ("轻快", ("+4%", "+3Hz")),
        ("平静", ("+0%", "+0Hz")),
    ],
)
def test_prosody_mapping(emotion: str | None, expected: tuple[str, str]):
    assert prosody_for_emotion(emotion) == expected


def test_edge_provider_voices_and_mocked_synthesis():
    calls: list[tuple[str, str, str, str]] = []
    wav_out = _dummy_wav(1.25)

    def fake_synth(text: str, voice_id: str, rate: str, pitch: str) -> bytes:
        calls.append((text, voice_id, rate, pitch))
        return b"FAKE-MP3-BYTES"

    def fake_transcode(mp3_bytes: bytes) -> tuple[bytes, float]:
        assert mp3_bytes == b"FAKE-MP3-BYTES"
        return wav_out, 1.25

    provider = EdgeTTSProvider(synthesizer=fake_synth, transcoder=fake_transcode)
    voices = provider.list_voices()
    assert len(voices) == len(EDGE_VOICES)
    assert provider.narrator_voice == NARRATOR_VOICE
    assert any(v.voice_id == "zh-CN-XiaoxiaoNeural" for v in voices)

    r1 = provider.synthesize("罗德岛小队，准备突围！", "zh-CN-XiaoxiaoNeural", emotion="焦急")
    r2 = provider.synthesize("注意警戒右侧。", "zh-CN-YunxiNeural", emotion="冷淡")
    assert calls == [
        ("罗德岛小队，准备突围！", "zh-CN-XiaoxiaoNeural", "+8%", "+2Hz"),
        ("注意警戒右侧。", "zh-CN-YunxiNeural", "-8%", "-3Hz"),
    ]
    assert r1.duration_sec == 1.25
    assert r1.chars == 11
    assert r1.cost_usd == 0.0

    # Multiple lines from EdgeTTSProvider must concatenate seamlessly via stdlib concat_wav.
    joined = concat_wav([r1.audio, r2.audio], gap_sec=0.25)
    assert joined.duration_sec == pytest.approx(2.75, abs=0.01)
    assert len(joined.timings) == 2


def test_edge_provider_validation_errors():
    provider = EdgeTTSProvider(
        synthesizer=lambda *_: b"mp3",
        transcoder=lambda _: (_dummy_wav(), 1.0),
    )
    with pytest.raises(TTSError, match="未知"):
        provider.synthesize("测试", "unknown-voice")
    with pytest.raises(TTSError, match="文本为空"):
        provider.synthesize("   ", "zh-CN-XiaoxiaoNeural")


def test_transcode_mp3_to_wav_errors(monkeypatch):
    with pytest.raises(TTSError, match="为空"):
        transcode_mp3_to_wav(b"")

    def fake_missing(*_args, **_kwargs):
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(subprocess, "run", fake_missing)
    with pytest.raises(TTSError, match="未找到"):
        transcode_mp3_to_wav(b"mp3")

    def fake_fail(*_args, **_kwargs):
        return subprocess.CompletedProcess(["ffmpeg"], 1, b"", b"invalid data")

    monkeypatch.setattr(subprocess, "run", fake_fail)
    with pytest.raises(TTSError, match="转码失败"):
        transcode_mp3_to_wav(b"mp3")

    def fake_bad_pcm(*_args, **_kwargs):
        return subprocess.CompletedProcess(["ffmpeg"], 0, b"\x01\x02\x03", b"")

    monkeypatch.setattr(subprocess, "run", fake_bad_pcm)
    with pytest.raises(TTSError, match="PCM"):
        transcode_mp3_to_wav(b"mp3")

    pcm_half_sec = b"\x00\x00" * round(0.5 * OUTPUT_SAMPLE_RATE)

    def fake_ok(*_args, **_kwargs):
        return subprocess.CompletedProcess(["ffmpeg"], 0, pcm_half_sec, b"")

    monkeypatch.setattr(subprocess, "run", fake_ok)
    out_wav, duration = transcode_mp3_to_wav(b"mp3")
    assert out_wav == _dummy_wav(0.5)
    assert duration == pytest.approx(0.5, abs=0.001)


def test_build_tts_provider_factory():
    assert isinstance(build_tts_provider("mock"), MockTTSProvider)
    assert isinstance(build_tts_provider("edge"), EdgeTTSProvider)
    assert isinstance(build_tts_provider(" EDGE "), EdgeTTSProvider)
    with pytest.raises(ValueError, match="不支持的 TTS_PROVIDER"):
        build_tts_provider("nonexistent")
