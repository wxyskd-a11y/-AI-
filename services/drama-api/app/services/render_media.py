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
from app.services.audio_mix import SfxCue, build_sfx_track, mix_episode_audio
from app.services.compositor import PuppetShotSpec, encode_puppet_segment

FPS = 24
SAMPLE_RATE = 48_000
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS
SIZES = {"16:9": (1280, 720), "9:16": (720, 1280)}
SIZES_1080P = {"16:9": (1920, 1080), "9:16": (1080, 1920)}
MAX_OUTPUT_BYTES = 256 * 1024 * 1024
MAX_RENDER_SECONDS = 25 * 60


def resolution_for(aspect: str, output_resolution: str = "720p") -> tuple[int, int]:
    if output_resolution == "1080p":
        return SIZES_1080P[aspect]
    return SIZES[aspect]


class RenderError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Caption:
    start: float
    end: float
    text: str
    speaker: str | None = None
    color: str | None = None


@dataclass(frozen=True)
class RenderShot:
    number: int
    frames: int
    motion: str
    image_url: str | None
    audio_url: str | None
    captions: tuple[Caption, ...]
    video_url: str | None = None
    wants_video: bool = False
    puppet: PuppetShotSpec | None = None
    sfx: tuple[str, ...] = ()


@dataclass(frozen=True)
class EditFile:
    kind: str
    path: Path
    start_frame: int
    frames: int


@dataclass(frozen=True)
class RenderedFiles:
    video: Path
    subtitle: Path
    subtitle_count: int
    video_shot_count: int = 0
    fallback_shot_nos: tuple[int, ...] = ()
    edit_files: tuple[EditFile, ...] = ()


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


def _ass_color(hex_rgb: str) -> str:
    """Convert ``#RRGGBB`` to ASS ``&H00BBGGRR`` primary colour format."""
    clean = hex_rgb.lstrip("#").upper()
    if len(clean) != 6:
        return "&H00FFFFFF"
    r, g, b = clean[0:2], clean[2:4], clean[4:6]
    return f"&H00{b}{g}{r}"


def make_ass(captions: Iterable[Caption], width: int, height: int) -> str:
    caption_list = list(captions)
    font = "Microsoft YaHei" if os.name == "nt" else "Noto Sans CJK SC"
    margin = width // 12
    scale = min(width, height) / 720.0
    base_size = round(38 * scale)
    color_size = round(42 * scale)
    base_outline = round(2.5 * scale, 1)
    color_outline = round(3.5 * scale, 1)
    default_style = (
        f"Style: Default,{font},{base_size},&H00FFFFFF,&H000000FF,&H00000000,&H60000000,"
        f"0,0,0,0,100,100,0,0,1,{base_outline},0.8,2,{margin},{margin},{round(height * 0.085)},1"
    )
    styles = [default_style]
    color_styles: dict[str, str] = {}
    for cue in caption_list:
        if cue.color:
            norm = cue.color.upper()
            if norm not in color_styles:
                style_name = f"Color_{norm.lstrip('#')}"
                color_styles[norm] = style_name
                ass_col = _ass_color(norm)
                v_margin = round(height * 0.075)
                styles.append(
                    f"Style: {style_name},{font},{color_size},{ass_col},"
                    f"&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,"
                    f"{color_outline},1.0,2,{margin},{margin},{v_margin},1"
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
        *styles,
        "",
        "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    events = [
        f"Dialogue: 0,{_clock(cue.start, srt=False)},{_clock(cue.end, srt=False)},"
        f"{color_styles.get(cue.color.upper(), 'Default') if cue.color else 'Default'},"
        f",0,0,0,,{_safe_text(cue.text)}"
        for cue in caption_list
        if round(cue.start * 100) < round(cue.end * 100)
    ]
    return "\n".join([*header, *events, ""])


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
    directory: Path,
    shots: list[RenderShot],
    aspect: str,
    read_asset: Callable[[str], bytes],
    *,
    output_resolution: str = "720p",
    bgm_url: str | None = None,
    bgm_volume: float = 0.20,
    sfx_urls: dict[str, str] | None = None,
    editing: bool = False,
) -> RenderedFiles:
    width, height = resolution_for(aspect, output_resolution)
    entries = ["ffconcat version 1.0"]
    captions: list[Caption] = []
    sfx_cues: list[SfxCue] = []
    custom_sfx_map = sfx_urls or {}
    frame = 0
    used_video = 0
    fallback: list[int] = []
    edit_files: list[EditFile] = []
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
            visual = f"shot-{index:04}.mp4" if editing else segment
            visual_caps = "" if editing else caps
            audio_data = read_asset(shot.audio_url) if shot.audio_url else None
            used_clip = False
            if shot.video_url:
                try:
                    _encode_clip(
                        directory,
                        read_asset(shot.video_url),
                        shot,
                        width,
                        height,
                        visual_caps,
                        visual,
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
                if shot.puppet is not None:
                    encode_puppet_segment(
                        directory,
                        shot.puppet,
                        shot.frames,
                        width,
                        height,
                        FPS,
                        visual_caps,
                        visual,
                        read_asset,
                        audio_bytes=audio_data,
                    )
                else:
                    if not shot.image_url:
                        raise RenderError("INVALID_RENDER_MEDIA")
                    inputs = image_input(directory, read_asset(shot.image_url))
                    vf = motion_filter(shot.motion, shot.frames, width, height)
                    _encode_shot(directory, inputs, vf + visual_caps, shot.frames, visual)
            if editing:
                edit_files.append(EditFile("shot", directory / visual, frame, shot.frames))
                if caps:
                    _encode_shot(
                        directory, ["-i", visual], "ass=captions.ass", shot.frames, segment
                    )
                else:
                    segment = visual
            pcm = _pcm(directory, shot.frames * SAMPLES_PER_FRAME, audio_data)
            audio.writeframesraw(pcm)
            if editing and audio_data is not None:
                voice = directory / f"voice-{index:04}.wav"
                with wave.open(str(voice), "wb") as track:
                    track.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
                    track.writeframes(pcm)
                edit_files.append(EditFile("voice", voice, frame, shot.frames))
            entries.extend((f"file {segment}", f"duration {shot.frames / FPS:.9f}"))
            offset = frame / FPS
            captions.extend(
                Caption(offset + c.start, offset + c.end, c.text, c.speaker, c.color)
                for c in shot.captions
            )
            for sfx_key in shot.sfx:
                custom_url = custom_sfx_map.get(sfx_key)
                custom_bytes = None
                if custom_url:
                    try:
                        custom_bytes = read_asset(custom_url)
                    except StorageError:
                        custom_bytes = None
                sfx_cues.append(SfxCue(offset_sec=offset, key=sfx_key, custom_bytes=custom_bytes))
            frame += shot.frames

    bgm_bytes: bytes | None = None
    if bgm_url:
        try:
            bgm_bytes = read_asset(bgm_url)
        except StorageError:
            bgm_bytes = None
    sfx_wav = build_sfx_track(
        directory, frame * SAMPLES_PER_FRAME, sfx_cues, sample_rate=SAMPLE_RATE
    )
    if editing:
        if bgm_bytes:
            edit_files.append(
                EditFile("bgm", write_edit_bgm(directory, bgm_bytes, bgm_volume, frame), 0, frame)
            )
        if sfx_wav:
            sfx_path = directory / "sfx.wav"
            if sfx_wav != sfx_path:
                sfx_path.write_bytes(sfx_wav.read_bytes())
            edit_files.append(EditFile("sfx", sfx_path, 0, frame))
    final_audio = mix_episode_audio(
        directory,
        directory / "timeline.wav",
        frame / FPS,
        bgm_bytes=bgm_bytes,
        bgm_volume=bgm_volume,
        sfx_wav=sfx_wav,
        run_ffmpeg_fn=run_ffmpeg,
    )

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
        final_audio.name,
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k" if (bgm_bytes or sfx_wav) else "128k",
        "-movflags",
        "+faststart",
        video.name,
    )
    if not 0 < video.stat().st_size <= MAX_OUTPUT_BYTES:
        raise RenderError("RENDER_OUTPUT_TOO_LARGE")
    subtitle.write_text(make_srt(captions), encoding="utf-8")
    return RenderedFiles(
        video, subtitle, len(captions), used_video, tuple(fallback), tuple(edit_files)
    )


def write_edit_bgm(directory: Path, data: bytes, volume: float, frames: int) -> Path:
    source = directory / "bgm-source.bin"
    source.write_bytes(data)
    run_ffmpeg(
        directory,
        "-stream_loop",
        "-1",
        "-i",
        source.name,
        "-vn",
        "-ac",
        "2",
        "-ar",
        str(SAMPLE_RATE),
        "-af",
        f"volume={volume:.4f}",
        "-t",
        f"{frames / FPS:.9f}",
        "-c:a",
        "pcm_s16le",
        "bgm.wav",
    )
    return directory / "bgm.wav"


def frame_count(seconds: float) -> int:
    if not math.isfinite(seconds) or seconds <= 0:
        raise RenderError("INVALID_RENDER_MEDIA")
    return math.ceil(seconds * FPS - 1e-9)
