"""Small WAV helpers built on the standard library."""

from __future__ import annotations

import io
import wave
from dataclasses import dataclass

from app.providers.tts.base import TTSError


@dataclass(frozen=True)
class ConcatResult:
    data: bytes
    duration_sec: float
    timings: list[tuple[float, float]]  # (start, end) of each input segment


def make_wav(frames: bytes, *, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit PCM frames in a WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(frames)
    return buffer.getvalue()


def concat_wav(segments: list[bytes], gap_sec: float = 0.25) -> ConcatResult:
    """Join WAV segments with ``gap_sec`` of silence between them."""
    if not segments:
        raise TTSError("没有可拼接的音频片段")
    params = None
    chunks: list[bytes] = []
    for raw in segments:
        try:
            with wave.open(io.BytesIO(raw), "rb") as handle:
                current = (handle.getnchannels(), handle.getsampwidth(), handle.getframerate())
                chunks.append(handle.readframes(handle.getnframes()))
        except (wave.Error, EOFError) as exc:
            raise TTSError("TTS 返回的不是有效的 WAV 音频") from exc
        if params is None:
            params = current
        elif params != current:
            raise TTSError("同一镜头的音频片段采样参数不一致，无法拼接")
    channels, width, rate = params  # type: ignore[misc]
    gap = b"\x00" * (round(gap_sec * rate) * channels * width)
    frame_size = channels * width

    out = bytearray()
    timings: list[tuple[float, float]] = []
    for index, chunk in enumerate(chunks):
        if index:
            out += gap
        start = len(out) // frame_size / rate
        out += chunk
        timings.append((round(start, 3), round(len(out) // frame_size / rate, 3)))

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(bytes(out))
    return ConcatResult(
        data=buffer.getvalue(),
        duration_sec=round(len(out) // frame_size / rate, 3),
        timings=timings,
    )


__all__ = ["ConcatResult", "concat_wav", "make_wav"]
