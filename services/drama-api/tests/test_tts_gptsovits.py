"""Offline unit tests for the local GPT-SoVITS WebAPI v2 adapter."""

from __future__ import annotations

import json
import shutil

import httpx
import pytest

from app.providers.tts.base import TTSError
from app.providers.tts.gptsovits import (
    OUTPUT_SAMPLE_RATE,
    GPTSoVitsTTSProvider,
    GPTSoVitsVoiceProfile,
    load_voice_profiles,
    normalize_wav_to_24k_mono,
    speed_for_emotion,
)
from app.providers.tts.mock import build_tts_provider
from app.providers.tts.wav import concat_wav, make_wav


def _sample_wav(seconds: float = 0.5, sample_rate: int = 32000) -> bytes:
    pcm = b"\x00\x08" * round(seconds * sample_rate)
    return make_wav(pcm, sample_rate=sample_rate)


def test_load_voice_profiles_inline_and_file(tmp_path):
    inline = json.dumps(
        {
            "ceobe_jp": {
                "label": "小刻日语",
                "ref_audio_path": "D:/refs/ceobe.wav",
                "prompt_text": "こんにちは",
                "prompt_lang": "ja",
                "text_lang": "ja",
                "gpt_weights": "weights/ceobe.ckpt",
                "sovits_weights": "weights/ceobe.pth",
            }
        },
        ensure_ascii=False,
    )
    profiles = load_voice_profiles(inline)
    assert len(profiles) == 1
    assert profiles[0].voice_id == "ceobe_jp"
    assert profiles[0].prompt_lang == "ja"
    assert profiles[0].gpt_weights == "weights/ceobe.ckpt"

    cfg = tmp_path / "voices.json"
    cfg.write_text(inline, encoding="utf-8")
    from_file = load_voice_profiles(str(cfg))
    assert from_file == profiles

    with pytest.raises(ValueError, match="不存在"):
        load_voice_profiles(str(tmp_path / "missing.json"))


def test_gptsovits_synthesize_weight_switching_and_emotion_speed():
    calls: list[tuple[str, str, dict | None]] = []
    out_wav = make_wav(b"\x00\x05" * 12000, sample_rate=OUTPUT_SAMPLE_RATE)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tts":
            body = json.loads(request.content.decode("utf-8"))
            calls.append((request.method, request.url.path, body))
            return httpx.Response(200, content=_sample_wav(0.5, 32000))
        calls.append((request.method, f"{request.url.path}?{request.url.query.decode()}", None))
        return httpx.Response(200, text="success")

    profiles = (
        GPTSoVitsVoiceProfile(
            voice_id="ceobe_jp",
            label="小刻",
            ref_audio_path="D:/refs/ceobe.wav",
            prompt_text="ハニービスケット！",
            prompt_lang="ja",
            text_lang="ja",
            gpt_weights="models/ceobe.ckpt",
            sovits_weights="models/ceobe.pth",
        ),
        GPTSoVitsVoiceProfile(
            voice_id="texas_jp",
            label="德克萨斯",
            ref_audio_path="D:/refs/texas.wav",
            prompt_text="了解。",
            prompt_lang="ja",
            text_lang="ja",
        ),
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = GPTSoVitsTTSProvider(
        base_url="http://127.0.0.1:9880",
        profiles=profiles,
        client=client,
        normalizer=lambda _: (out_wav, 0.5),
    )
    assert [v.voice_id for v in provider.list_voices()] == ["ceobe_jp", "texas_jp"]
    assert provider.narrator_voice == "ceobe_jp"

    r1 = provider.synthesize("ハニービスケット食べたい！", "ceobe_jp", emotion="开心")
    r2 = provider.synthesize("お腹すいた！", "ceobe_jp", emotion="惊恐")
    assert r1.duration_sec == 0.5 and r1.cost_usd == 0.0
    # Weights are switched once for ceobe_jp and cached across the second call.
    weight_calls = [c for c in calls if c[1].startswith("/set_")]
    assert len(weight_calls) == 2
    tts_bodies = [c[2] for c in calls if c[1] == "/tts"]
    assert tts_bodies[0]["ref_audio_path"] == "D:/refs/ceobe.wav"
    assert tts_bodies[0]["prompt_lang"] == "ja"
    assert tts_bodies[0]["speed_factor"] == speed_for_emotion(1.0, "开心")
    assert tts_bodies[1]["speed_factor"] == speed_for_emotion(1.0, "惊恐")

    joined = concat_wav([r1.audio, r2.audio], gap_sec=0.25)
    assert joined.duration_sec == pytest.approx(1.25, abs=0.01)


def test_gptsovits_errors_and_factory():
    def bad_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "ref_audio_path not found"})

    provider = GPTSoVitsTTSProvider(
        profiles=(GPTSoVitsVoiceProfile("v1", "V1", "D:/missing.wav"),),
        client=httpx.Client(transport=httpx.MockTransport(bad_handler)),
    )
    with pytest.raises(TTSError, match="HTTP 400"):
        provider.synthesize("hello", "v1")
    with pytest.raises(TTSError, match="未知"):
        provider.synthesize("hello", "unknown")
    with pytest.raises(TTSError, match="为空"):
        provider.synthesize("   ", "v1")

    built = build_tts_provider(
        "gptsovits",
        gptsovits_base_url="http://127.0.0.1:9880",
        gptsovits_voices_json=json.dumps({"a": {"ref_audio_path": "D:/a.wav"}}),
    )
    assert isinstance(built, GPTSoVitsTTSProvider)
    assert [v.voice_id for v in built.list_voices()] == ["a"]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg")
def test_normalize_32khz_wav_to_24khz_mono():
    wav_32k = _sample_wav(0.25, sample_rate=32000)
    wav_24k, dur = normalize_wav_to_24k_mono(wav_32k)
    assert wav_24k[:4] == b"RIFF"
    assert dur == pytest.approx(0.25, abs=0.01)
