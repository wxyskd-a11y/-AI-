"""M8 audio mixing: procedural comedy SFX synthesizer + FFmpeg BGM auto-ducking."""

from __future__ import annotations

import array
import math
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

SAMPLE_RATE = 48_000

BUILTIN_SFX: tuple[str, ...] = ("pop", "boing", "shock", "sparkle", "whoosh", "bonk")


@dataclass(frozen=True)
class SfxCue:
    offset_sec: float
    key: str
    custom_bytes: bytes | None = None


def _synth_builtin_pcm(key: str, sample_rate: int = SAMPLE_RATE) -> array.array:
    """Generate crisp 16-bit signed mono PCM samples for built-in comedy SFX."""
    key = key.strip().lower()
    if key == "pop":
        n = int(sample_rate * 0.14)
        out = array.array("h", [0] * n)
        phase = 0.0
        for i in range(n):
            t = i / sample_rate
            freq = 280.0 + 900.0 * (i / n)
            env = math.sin(math.pi * (i / n)) * math.exp(-t * 14.0)
            phase += 2.0 * math.pi * freq / sample_rate
            out[i] = int(max(-1.0, min(1.0, math.sin(phase) * env * 0.65)) * 32767)
        return out

    if key == "boing":
        n = int(sample_rate * 0.36)
        out = array.array("h", [0] * n)
        phase = 0.0
        for i in range(n):
            t = i / sample_rate
            freq = (
                180.0
                + 340.0 * (1.0 - math.exp(-t * 9.0))
                + 45.0 * math.sin(2.0 * math.pi * 16.0 * t)
            )
            env = math.exp(-t * 5.2)
            phase += 2.0 * math.pi * freq / sample_rate
            out[i] = int(max(-1.0, min(1.0, math.sin(phase) * env * 0.55)) * 32767)
        return out

    if key == "shock":
        n = int(sample_rate * 0.45)
        out = array.array("h", [0] * n)
        for i in range(n):
            t = i / sample_rate
            env = math.exp(-t * 6.0)
            # Dissonant anime sting chord (low impact + minor 2nd shimmer)
            val = (
                0.45 * math.sin(2.0 * math.pi * 110.0 * t)
                + 0.30 * math.sin(2.0 * math.pi * 622.25 * t)
                + 0.25 * math.sin(2.0 * math.pi * 659.25 * t)
            )
            out[i] = int(max(-1.0, min(1.0, val * env * 0.65)) * 32767)
        return out

    if key == "sparkle":
        notes = (880.0, 1108.73, 1318.51, 1760.0)
        step = int(sample_rate * 0.085)
        n = step * len(notes) + int(sample_rate * 0.14)
        out = array.array("h", [0] * n)
        for idx, freq in enumerate(notes):
            start = idx * step
            dur = int(sample_rate * 0.20)
            for j in range(dur):
                pos = start + j
                if pos >= n:
                    break
                t = j / sample_rate
                env = math.exp(-t * 12.0)
                s = int(math.sin(2.0 * math.pi * freq * t) * env * 0.38 * 32767)
                out[pos] = max(-32768, min(32767, out[pos] + s))
        return out

    if key == "whoosh":
        n = int(sample_rate * 0.28)
        out = array.array("h", [0] * n)
        # Deterministic LCG pseudo-noise shaped by a smooth low-pass running average.
        state = 1234567
        acc = 0.0
        for i in range(n):
            state = (1103515245 * state + 12345) & 0x7FFFFFFF
            white = (state / 0x3FFFFFFF) - 1.0
            cutoff = 0.06 + 0.25 * math.sin(math.pi * (i / n))
            acc += cutoff * (white - acc)
            env = math.sin(math.pi * (i / n)) ** 1.6
            out[i] = int(max(-1.0, min(1.0, acc * env * 0.85)) * 32767)
        return out

    # Default / "bonk": comic hollow wood knock
    n = int(sample_rate * 0.18)
    out = array.array("h", [0] * n)
    phase = 0.0
    for i in range(n):
        t = i / sample_rate
        freq = 440.0 * math.exp(-t * 9.0) + 120.0
        env = math.exp(-t * 22.0)
        phase += 2.0 * math.pi * freq / sample_rate
        out[i] = int(max(-1.0, min(1.0, math.sin(phase) * env * 0.72)) * 32767)
    return out


def _decode_custom_sfx(directory: Path, data: bytes, sample_rate: int = SAMPLE_RATE) -> array.array:
    src = directory / "sfx_custom.bin"
    dst = directory / "sfx_custom.pcm"
    src.write_bytes(data)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            src.name,
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-t",
            "4",
            "-c:a",
            "pcm_s16le",
            "-f",
            "s16le",
            dst.name,
        ],
        cwd=directory,
        capture_output=True,
        check=True,
        timeout=30,
    )
    arr = array.array("h")
    arr.frombytes(dst.read_bytes())
    return arr


def build_sfx_track(
    directory: Path,
    total_samples: int,
    cues: list[SfxCue],
    *,
    sample_rate: int = SAMPLE_RATE,
) -> Path | None:
    """Render all SFX cues onto a silent timeline and write ``sfx.wav`` (or None if empty)."""
    if not cues or total_samples <= 0:
        return None
    buf = array.array("h", [0] * total_samples)
    any_written = False
    for cue in cues:
        start = max(0, int(round(cue.offset_sec * sample_rate)))
        if start >= total_samples:
            continue
        if cue.custom_bytes:
            try:
                samples = _decode_custom_sfx(directory, cue.custom_bytes, sample_rate)
            except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired):
                continue
        elif cue.key in BUILTIN_SFX:
            samples = _synth_builtin_pcm(cue.key, sample_rate)
        else:
            continue
        end = min(total_samples, start + len(samples))
        for idx in range(end - start):
            merged = buf[start + idx] + samples[idx]
            buf[start + idx] = max(-32768, min(32767, merged))
        any_written = True

    if not any_written:
        return None
    out_path = directory / "sfx.wav"
    with wave.open(str(out_path), "wb") as writer:
        writer.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        writer.writeframes(buf.tobytes())
    return out_path


def mix_episode_audio(
    directory: Path,
    voice_wav: Path,
    total_seconds: float,
    *,
    bgm_bytes: bytes | None = None,
    bgm_volume: float = 0.20,
    sfx_wav: Path | None = None,
    run_ffmpeg_fn,
) -> Path:
    """Mix voice + auto-ducked BGM + SFX into ``mixed.wav``; return ``voice_wav`` if no extras."""
    if not bgm_bytes and sfx_wav is None:
        return voice_wav

    mixed = directory / "mixed.wav"
    if bgm_bytes:
        bgm_path = directory / "bgm.bin"
        bgm_path.write_bytes(bgm_bytes)
        vol = max(0.0, min(1.0, float(bgm_volume)))
        inputs = [
            "-i",
            voice_wav.name,
            "-stream_loop",
            "-1",
            "-i",
            bgm_path.name,
        ]
        # Voice triggers sidechain compression on BGM so dialogue stays crystal clear.
        filter_parts = [
            "[0:a]asplit=2[v_main][v_sc]",
            f"[1:a]aresample={SAMPLE_RATE},aformat=channel_layouts=mono,"
            f"atrim=duration={total_seconds:.6f},asetpts=PTS-STARTPTS,"
            f"volume={vol:.3f}[bgm_pre]",
            "[bgm_pre][v_sc]sidechaincompress=threshold=0.02:ratio=6:attack=30:release=350[bgm_duck]",
        ]
        if sfx_wav is not None:
            inputs.extend(["-i", sfx_wav.name])
            filter_parts.append(
                "[v_main][bgm_duck][2:a]amix=inputs=3:duration=first:normalize=0,"
                "alimiter=limit=0.95[out]"
            )
        else:
            filter_parts.append(
                "[v_main][bgm_duck]amix=inputs=2:duration=first:normalize=0,"
                "alimiter=limit=0.95[out]"
            )
        run_ffmpeg_fn(
            directory,
            *inputs,
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[out]",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            mixed.name,
        )
        return mixed

    # Voice + SFX only.
    assert sfx_wav is not None
    run_ffmpeg_fn(
        directory,
        "-i",
        voice_wav.name,
        "-i",
        sfx_wav.name,
        "-filter_complex",
        "[0:a][1:a]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[out]",
        "-map",
        "[out]",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        mixed.name,
    )
    return mixed
