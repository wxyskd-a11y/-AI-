"""Local FFmpeg renderer with frame-aligned captions and audio."""

from __future__ import annotations

import math
import os
import subprocess
import time
import wave
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from app.providers.storage.base import StorageError
from app.providers.video.base import has_mp4_header

FPS = 24
SAMPLE_RATE = 48_000
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS
SIZES = {"16:9": (1280, 720), "9:16": (720, 1280)}
MAX_OUTPUT_BYTES = 256 * 1024 * 1024
MAX_RENDER_SECONDS = 25 * 60


class RenderError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Caption:
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class RenderShot:
    number: int
    frames: int
    motion: str
    image_url: str
    audio_url: str | None
    captions: tuple[Caption, ...]
    video_url: str | None = None
    wants_video: bool = False


@dataclass(frozen=True)
class RenderedFiles:
    video: Path
    subtitle: Path
    subtitle_count: int
    video_shot_count: int = 0
    fallback_shot_nos: tuple[int, ...] = ()


def _clock(seconds: float, *, srt: bool) -> str:
    scale = 1000 if srt else 100
    total = round(seconds * scale)
    whole, fraction = divmod(total, scale)
    minutes, second = divmod(whole, 60)
    hour, minute = divmod(minutes, 60)
    if srt:
        return f"{hour:02}:{minute:02}:{second:02},{fraction:03}"
    return f"{hour}:{minute:02}:{second:02}.{fraction:02}"


def _safe_text(text: str) -> str:
    # Literal braces and slashes cannot become libass overrides or escape sequences.
    return " ".join(text.split()).replace("\\", "＼").replace("{", "｛").replace("}", "｝")


def make_srt(captions: Iterable[Caption]) -> str:
    blocks = [
        f"{i}\n{_clock(cue.start, srt=True)} --> {_clock(cue.end, srt=True)}\n"
        f"{_safe_text(cue.text)}\n"
        for i, cue in enumerate(captions, 1)
    ]
    return "\n".join(blocks)


def make_ass(captions: Iterable[Caption], width: int, height: int) -> str:
    font = "Microsoft YaHei" if os.name == "nt" else "Noto Sans CJK SC"
    margin = width // 12
    style = (
        f"Style: Default,{font},38,&H00FFFFFF,&H000000FF,&H00000000,&H60000000,"
        f"0,0,0,0,100,100,0,0,1,2.5,0.8,2,{margin},{margin},{round(height * 0.085)},1"
    )
    header = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
        "Alignment,MarginL,MarginR,MarginV,Encoding",
        style,
        "",
        "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    captions = [
        f"Dialogue: 0,{_clock(cue.start, srt=False)},{_clock(cue.end, srt=False)},"
        f"Default,,0,0,0,,{_safe_text(cue.text)}"
        for cue in captions
        if round(cue.start * 100) < round(cue.end * 100)
    ]
    return "\n".join([*header, *captions, ""])


def motion_filter(motion: str, frames: int, width: int, height: int) -> str:
    t = f"on/{max(frames - 1, 1)}"
    x, y = "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
    z = "1.10"
    if motion == "push_in":
        z = f"1.02+0.10*{t}"
    elif motion == "pull_out":
        z = f"1.12-0.10*{t}"
    elif motion in ("pan_left", "pan_right"):
        x = f"(iw-iw/zoom)*({'1-' if motion == 'pan_left' else ''}{t})"
    elif motion in ("tilt_up", "tilt_down"):
        y = f"(ih-ih/zoom)*({'1-' if motion == 'tilt_up' else ''}{t})"
    elif motion == "shake":
        x = "(iw-iw/zoom)*(0.5+0.35*sin(on*0.71))"
        y = "(ih-ih/zoom)*(0.5+0.30*sin(on*1.13))"
    else:
        z = "1"
    return (
        f"scale={width * 2}:{height * 2}:force_original_aspect_ratio=increase,"
        f"crop={width * 2}:{height * 2},setsar=1,"
        f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={width}x{height}:fps={FPS},"
        "setsar=1,format=yuv420p"
    )


def run_ffmpeg(directory: Path, *args: str, timeout: int = 180) -> None:
    try:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
            cwd=directory,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        raise RenderError("FFMPEG_UNAVAILABLE") from None
    except subprocess.TimeoutExpired:
        raise RenderError("RENDER_TIMEOUT") from None
    except subprocess.CalledProcessError as exc:
        # Caller logs a traceback; the API returns only the stable error code.
        detail = exc.stderr.decode("utf-8", errors="replace").strip()[-1000:]
        raise RenderError("FFMPEG_FAILED") from RuntimeError(detail)


def _image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise RenderError("INVALID_RENDER_MEDIA")


def image_input(directory: Path, data: bytes) -> list[str]:
    name = f"frame.{_image_type(data)}"
    (directory / name).write_bytes(data)
    return ["-f", "image2", "-pattern_type", "none", "-i", name]


def _encode_shot(
    directory: Path,
    inputs: list[str],
    vf: str,
    frames: int,
    segment: str,
    *,
    stream: str = "0:v:0",
) -> None:
    run_ffmpeg(
        directory,
        "-filter_threads",
        "1",
        "-threads",
        "2",
        *inputs,
        "-map",
        stream,
        "-abort_on",
        "empty_output",
        "-frames:v",
        str(frames),
        "-vf",
        vf,
        "-an",
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-preset",
        "veryfast",
        "-crf",
        "21",
        "-bf",
        "0",
        "-video_track_timescale",
        "24000",
        segment,
    )


def _encode_clip(
    directory: Path,
    data: bytes,
    shot: RenderShot,
    width: int,
    height: int,
    caps: str,
    segment: str,
) -> None:
    if not has_mp4_header(data):
        raise RenderError("INVALID_VIDEO_CLIP")
    (directory / "clip.mp4").write_bytes(data)
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
        f"setsar=1,setpts=PTS-STARTPTS,fps={FPS},"
        f"tpad=stop_mode=clone:stop={shot.frames},format=yuv420p{caps}"
    )
    _encode_shot(
        directory,
        ["-protocol_whitelist", "file", "-f", "mov", "-i", "clip.mp4"],
        vf,
        shot.frames,
        segment,
        stream="0:V:0",
    )


def _pcm(directory: Path, samples: int, data: bytes | None) -> bytes:
    if data is None:
        return bytes(samples * 2)
    (directory / "input.wav").write_bytes(data)
    run_ffmpeg(
        directory,
        "-f",
        "wav",
        "-i",
        "input.wav",
        "-vn",
        "-ac",
        "1",
        "-af",
        f"aresample={SAMPLE_RATE},apad,atrim=end_sample={samples}",
        "-ar",
        str(SAMPLE_RATE),
        "-c:a",
        "pcm_s16le",
        "-f",
        "s16le",
        "shot.pcm",
    )
    pcm = (directory / "shot.pcm").read_bytes()
    if len(pcm) != samples * 2:
        raise RenderError("INVALID_RENDER_MEDIA")
    return pcm


def render_files(
    directory: Path, shots: list[RenderShot], aspect: str, read_asset: Callable[[str], bytes]
) -> RenderedFiles:
    width, height = SIZES[aspect]
    entries = ["ffconcat version 1.0"]
    captions: list[Caption] = []
    frame = 0
    used_video = 0
    fallback: list[int] = []
    deadline = time.monotonic() + MAX_RENDER_SECONDS
    with wave.open(str(directory / "timeline.wav"), "wb") as audio:
        audio.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for index, shot in enumerate(shots, 1):
            if time.monotonic() >= deadline:
                raise RenderError("RENDER_TIMEOUT")
            caps = ""
            if shot.captions:
                (directory / "captions.ass").write_text(
                    make_ass(shot.captions, width, height), encoding="utf-8"
                )
                caps = ",ass=captions.ass"
            segment = f"segment-{index:04}.mp4"
            used_clip = False
            if shot.video_url:
                try:
                    _encode_clip(
                        directory, read_asset(shot.video_url), shot, width, height, caps, segment
                    )
                    used_video += 1
                    used_clip = True
                except StorageError:
                    pass
                except RenderError as exc:
                    if exc.code not in {
                        "INVALID_VIDEO_CLIP",
                        "INVALID_RENDER_MEDIA",
                        "FFMPEG_FAILED",
                    }:
                        raise
            if not used_clip:
                if shot.wants_video:
                    fallback.append(shot.number)
                inputs = image_input(directory, read_asset(shot.image_url))
                vf = motion_filter(shot.motion, shot.frames, width, height)
                _encode_shot(directory, inputs, vf + caps, shot.frames, segment)
            data = read_asset(shot.audio_url) if shot.audio_url else None
            audio.writeframesraw(_pcm(directory, shot.frames * SAMPLES_PER_FRAME, data))
            entries.extend((f"file {segment}", f"duration {shot.frames / FPS:.9f}"))
            offset = frame / FPS
            captions.extend(
                Caption(offset + c.start, offset + c.end, c.text) for c in shot.captions
            )
            frame += shot.frames

    (directory / "concat.ffconcat").write_text("\n".join(entries) + "\n", encoding="ascii")
    video, subtitle = directory / "episode.mp4", directory / "episode.srt"
    run_ffmpeg(
        directory,
        "-f",
        "concat",
        "-safe",
        "1",
        "-i",
        "concat.ffconcat",
        "-i",
        "timeline.wav",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        video.name,
    )
    if not 0 < video.stat().st_size <= MAX_OUTPUT_BYTES:
        raise RenderError("RENDER_OUTPUT_TOO_LARGE")
    subtitle.write_text(make_srt(captions), encoding="utf-8")
    return RenderedFiles(video, subtitle, len(captions), used_video, tuple(fallback))


def frame_count(seconds: float) -> int:
    if not math.isfinite(seconds) or seconds <= 0:
        raise RenderError("INVALID_RENDER_MEDIA")
    return math.ceil(seconds * FPS - 1e-9)
