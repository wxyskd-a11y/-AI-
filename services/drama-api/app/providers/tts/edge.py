"""Free neural speech adapter backed by Microsoft Edge TTS (``edge-tts``).

``edge-tts`` streams MP3 audio without an API key or billing. This adapter
collects the audio chunks and transcodes them via FFmpeg into 16-bit mono
24 kHz PCM WAV so ``concat_wav`` and M4 rendering work identically to mock TTS.
"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import edge_tts

from app.providers.tts.base import TTSError, TTSResult, Voice
from app.providers.tts.wav import make_wav

OUTPUT_SAMPLE_RATE = 24000
NARRATOR_VOICE = "zh-CN-YunyangNeural"

# Verified live against ``edge-tts --list-voices`` (edge-tts 7.4.2, 2026-12-04).
# Standard Mandarin voices come first so auto-assignment stays clean for 4-6 person casts.
EDGE_VOICES: tuple[Voice, ...] = (
    Voice("zh-CN-XiaoxiaoNeural", "晓晓 · 温暖女声"),
    Voice("zh-CN-YunxiNeural", "云希 · 清爽男声"),
    Voice("zh-CN-XiaoyiNeural", "晓伊 · 活泼少女"),
    Voice("zh-CN-YunjianNeural", "云健 · 沉稳磁性男声"),
    Voice("zh-CN-YunxiaNeural", "云夏 · 少年男声"),
    Voice("zh-CN-YunyangNeural", "云扬 · 沉稳播音（默认旁白）"),
    Voice("zh-CN-shaanxi-XiaoniNeural", "晓妮 · 明亮女声"),
    Voice("zh-CN-liaoning-XiaobeiNeural", "晓北 · 俏皮女声"),
    # Japanese neural voices (for anime/二创 Japanese voice tracks via explicit voice override).
    Voice("ja-JP-NanamiNeural", "Nanami · 日语女声"),
    Voice("ja-JP-AoiNeural", "Aoi · 日语元气少女"),
    Voice("ja-JP-MayuNeural", "Mayu · 日语甜美女声"),
    Voice("ja-JP-KeitaNeural", "Keita · 日语男声"),
)
_VOICE_IDS = frozenset(voice.voice_id for voice in EDGE_VOICES)

_URGENT_HINTS = ("急", "怒", "吼", "惊", "慌", "紧张", "激动", "焦", "喝", "斥")
_LOW_HINTS = ("悲", "泣", "冷", "沉", "疲", "叹", "低", "漠", "讽", "肃")
_BRIGHT_HINTS = ("喜", "笑", "轻快", "雀跃", "俏", "欢")

Mp3Synthesizer = Callable[[str, str, str, str], bytes]
WavTranscoder = Callable[[bytes], tuple[bytes, float]]


def prosody_for_emotion(emotion: str | None) -> tuple[str, str]:
    """Map an optional Chinese emotion label to gentle Edge TTS ``(rate, pitch)``."""
    text = (emotion or "").strip()
    if not text:
        return "+0%", "+0Hz"
    if any(hint in text for hint in _URGENT_HINTS):
        return "+8%", "+2Hz"
    if any(hint in text for hint in _LOW_HINTS):
        return "-8%", "-3Hz"
    if any(hint in text for hint in _BRIGHT_HINTS):
        return "+4%", "+3Hz"
    return "+0%", "+0Hz"


async def _fetch_mp3_async(text: str, voice_id: str, rate: str, pitch: str) -> bytes:
    communicate = edge_tts.Communicate(text=text, voice=voice_id, rate=rate, pitch=pitch)
    chunks: list[bytes] = []
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio":
            data = chunk.get("data")
            if isinstance(data, bytes) and data:
                chunks.append(data)
    return b"".join(chunks)


def _default_fetch_mp3(text: str, voice_id: str, rate: str, pitch: str) -> bytes:
    try:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            audio = asyncio.run(_fetch_mp3_async(text, voice_id, rate, pitch))
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                audio = pool.submit(
                    asyncio.run, _fetch_mp3_async(text, voice_id, rate, pitch)
                ).result()
    except Exception as exc:
        raise TTSError(f"Edge TTS 合成失败（{type(exc).__name__}）：{exc}") from None
    if not audio:
        raise TTSError("Edge TTS 返回了空音频")
    return audio


def transcode_mp3_to_wav(
    mp3_bytes: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    sample_rate: int = OUTPUT_SAMPLE_RATE,
    timeout: float = 30.0,
) -> tuple[bytes, float]:
    """Transcode MP3 bytes into 16-bit mono PCM WAV and return ``(wav, duration_sec)``."""
    if not mp3_bytes:
        raise TTSError("待转码的音频内容为空")
    # Stream raw 16-bit PCM instead of ``-f wav pipe:1`` so RIFF/data headers
    # carry exact byte lengths (non-seekable WAV pipes leave 0xFFFFFFFF sizes).
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "mp3",
        "-i",
        "pipe:0",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        completed = subprocess.run(
            cmd,
            input=mp3_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        raise TTSError(f"未找到 {ffmpeg_bin}，无法将 Edge TTS 音频转为 WAV") from None
    except subprocess.TimeoutExpired:
        raise TTSError("FFmpeg 音频转码超时") from None

    if completed.returncode != 0 or not completed.stdout:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise TTSError(f"FFmpeg 音频转码失败：{stderr or completed.returncode}")

    pcm_bytes = completed.stdout
    if len(pcm_bytes) < 2 or len(pcm_bytes) % 2 != 0:
        raise TTSError("FFmpeg 转码输出的 PCM 字节长度不合法")
    frame_count = len(pcm_bytes) // 2
    duration = round(frame_count / sample_rate, 3)
    wav_bytes = make_wav(pcm_bytes, sample_rate=sample_rate, channels=1)
    return wav_bytes, duration


class EdgeTTSProvider:
    name = "edge"
    model = "edge-tts-neural"

    def __init__(
        self,
        *,
        synthesizer: Mp3Synthesizer = _default_fetch_mp3,
        transcoder: WavTranscoder = transcode_mp3_to_wav,
    ) -> None:
        self._synthesizer = synthesizer
        self._transcoder = transcoder

    def list_voices(self) -> list[Voice]:
        return list(EDGE_VOICES)

    @property
    def narrator_voice(self) -> str:
        return NARRATOR_VOICE

    def synthesize(self, text: str, voice_id: str, *, emotion: str | None = None) -> TTSResult:
        if voice_id not in _VOICE_IDS:
            raise TTSError(f"未知的 Edge TTS 音色：{voice_id}")
        chars = len("".join(text.split()))
        if chars == 0:
            raise TTSError("文本为空，无法合成")
        rate, pitch = prosody_for_emotion(emotion)
        mp3_bytes = self._synthesizer(text, voice_id, rate, pitch)
        wav_bytes, duration_sec = self._transcoder(mp3_bytes)
        return TTSResult(
            audio=wav_bytes,
            duration_sec=duration_sec,
            chars=chars,
            cost_usd=0.0,
        )


__all__ = [
    "EDGE_VOICES",
    "NARRATOR_VOICE",
    "OUTPUT_SAMPLE_RATE",
    "EdgeTTSProvider",
    "prosody_for_emotion",
    "transcode_mp3_to_wav",
]
