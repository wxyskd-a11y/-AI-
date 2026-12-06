"""M7 layered puppet compositor: background plate + animated RGBA character sprites -> H.264."""

from __future__ import annotations

import io
import math
import struct
import subprocess
import wave
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw

from app.models.rig import PartKeyframe, RigRead
from app.services.rig_compositor import PreparedRig

ENTER_SEC = 0.35
TRANSITION_SEC = 0.25
RMS_OPEN_THRESHOLD = 450.0

#: (x_ratio, bottom_y_ratio, target_height_ratio, z_order)
_SLOT_LAYOUT: dict[str, tuple[float, float, float, int]] = {
    "left": (0.27, 0.99, 0.68, 0),
    "center": (0.50, 0.99, 0.72, 1),
    "right": (0.73, 0.99, 0.68, 0),
    "fg_left": (0.15, 1.05, 0.80, 2),
    "fg_right": (0.85, 1.05, 0.80, 2),
}


@dataclass(frozen=True)
class PuppetCue:
    start: float
    end: float
    speaker: str
    expression: str


@dataclass(frozen=True)
class PuppetLayerSpec:
    character: str
    position: str
    view: str
    default_expression: str
    scale: float
    enter: str
    flip: bool
    #: Maps ``(expression, variant)`` -> ``s3://...`` URL for this character & view.
    sprites: dict[tuple[str, str], str]
    #: ``"auto"``: wide waist-up sprites flush to bottom edge; tall standing sprites rest on floor.
    anchor: str = "auto"
    steady: bool = False
    rig: RigRead | None = None
    part_motion: dict[str, list[PartKeyframe]] = field(default_factory=dict)


@dataclass(frozen=True)
class PuppetShotSpec:
    background_url: str
    layers: tuple[PuppetLayerSpec, ...]
    cues: tuple[PuppetCue, ...]
    transition_in: str = "cut"
    overlay: str = "none"


def ease_out_back(t: float, overshoot: float = 1.70158) -> float:
    """Smooth deceleration with a playful overshoot used for chibi slide-ins."""
    t = max(0.0, min(1.0, t))
    c3 = overshoot + 1.0
    return 1.0 + c3 * ((t - 1.0) ** 3) + overshoot * ((t - 1.0) ** 2)


def frame_rms_levels(wav_bytes: bytes | None, frames: int, fps: int) -> list[float]:
    """Compute per-frame 16-bit PCM RMS amplitude from a WAV buffer (for lip-sync)."""
    if not wav_bytes or frames <= 0:
        return [0.0] * max(frames, 0)
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            channels = reader.getnchannels()
            width = reader.getsampwidth()
            rate = reader.getframerate()
            raw = reader.readframes(reader.getnframes())
    except (wave.Error, EOFError):
        return [0.0] * frames
    if width != 2 or channels < 1 or rate <= 0:
        return [0.0] * frames

    total_samples = len(raw) // (2 * channels)
    if total_samples == 0:
        return [0.0] * frames
    samples_per_frame = rate / fps
    levels: list[float] = []
    for idx in range(frames):
        s0 = int(idx * samples_per_frame)
        s1 = min(total_samples, max(s0 + 1, int((idx + 1) * samples_per_frame)))
        if s0 >= total_samples:
            levels.append(0.0)
            continue
        start_b = s0 * 2 * channels
        end_b = s1 * 2 * channels
        chunk = raw[start_b:end_b]
        count = len(chunk) // 2
        if count <= 0:
            levels.append(0.0)
            continue
        vals = struct.unpack(f"<{count}h", chunk)
        mean_sq = sum(v * v for v in vals) / count
        levels.append(math.sqrt(mean_sq))
    return levels


def _cover_background(data: bytes, width: int, height: int) -> Image.Image:
    with Image.open(io.BytesIO(data)) as img:
        rgb = img.convert("RGB")
        src_w, src_h = rgb.size
        scale = max(width / src_w, height / src_h)
        new_w, new_h = max(width, round(src_w * scale)), max(height, round(src_h * scale))
        resized = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
        left = (new_w - width) // 2
        top = (new_h - height) // 2
        return resized.crop((left, top, left + width, top + height)).convert("RGBA")


def _load_sprite(data: bytes, target_height: int, *, flip: bool) -> Image.Image:
    with Image.open(io.BytesIO(data)) as img:
        rgba = img.convert("RGBA")
        if flip:
            rgba = rgba.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        src_w, src_h = rgba.size
        if src_h <= 0 or src_w <= 0:
            return rgba
        scale = target_height / src_h
        new_w = max(1, round(src_w * scale))
        new_h = max(1, round(target_height))
        return rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)


@lru_cache(maxsize=4)
def _halftone_overlay(width: int, height: int) -> Image.Image:
    """Procedural soft comic halftone dot border in the top-left & bottom-right corners."""
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    step = max(12, width // 64)
    span_x = width * 0.28
    span_y = height * 0.34
    for corner_x, corner_y, color in (
        (0, 0, (255, 196, 232)),
        (width, height, (214, 186, 255)),
    ):
        for y in range(0, height, step):
            dy = abs(y - corner_y)
            if dy > span_y:
                continue
            for x in range(0, width, step):
                dx = abs(x - corner_x)
                if dx > span_x:
                    continue
                dist = math.hypot(dx / span_x, dy / span_y)
                if dist >= 1.0:
                    continue
                strength = (1.0 - dist) ** 1.4
                radius = max(1, round((step * 0.36) * strength))
                alpha = int(145 * strength)
                draw.ellipse(
                    (x - radius, y - radius, x + radius, y + radius),
                    fill=(*color, alpha),
                )
    return overlay


def _composite_clipped(canvas: Image.Image, sprite: Image.Image, x: int, y: int) -> None:
    """Alpha-composite ``sprite`` onto ``canvas`` even when partially off-screen."""
    cw, ch = canvas.size
    sw, sh = sprite.size
    left = max(0, -x)
    top = max(0, -y)
    right = min(sw, cw - x)
    bottom = min(sh, ch - y)
    if left >= right or top >= bottom:
        return
    region = (
        sprite
        if (left == 0 and top == 0 and right == sw and bottom == sh)
        else sprite.crop((left, top, right, bottom))
    )
    canvas.alpha_composite(region, (max(0, x), max(0, y)))


def _resolve_sprite_url(
    sprites: dict[tuple[str, str], str], expression: str, variant: str
) -> str | None:
    for candidate in (
        (expression, variant),
        (expression, "base"),
        ("neutral", variant),
        ("neutral", "base"),
    ):
        if candidate in sprites:
            return sprites[candidate]
    return next(iter(sprites.values()), None)


def _active_expression(
    character: str, default_expression: str, cues: tuple[PuppetCue, ...], t: float
) -> tuple[str, bool]:
    """Return ``(expression, is_speaking)`` for ``character`` at time ``t``."""
    chosen = default_expression
    speaking = False
    for cue in cues:
        if cue.speaker != character:
            continue
        if cue.start <= t < cue.end:
            return cue.expression, True
        if cue.end <= t:
            chosen = cue.expression
    return chosen, speaking


def _rig_mouth_tracks(
    levels: list[float], cues: tuple[PuppetCue, ...], fps: int
) -> dict[str, bytearray]:
    tracks: dict[str, bytearray] = {}
    for cue in cues:
        start = max(0, math.ceil(cue.start * fps))
        end = min(len(levels), math.ceil(cue.end * fps))
        if start >= end:
            continue
        ordered = sorted(levels[start:end])
        threshold = max(280.0, ordered[int((len(ordered) - 1) * 0.9)] * 0.16)
        track = tracks.setdefault(cue.speaker, bytearray(len(levels)))
        opened = False
        for index in range(start, end):
            opened = levels[index] >= threshold * (0.57 if opened else 1)
            track[index] = opened
    return tracks


def iter_composite_frames(
    spec: PuppetShotSpec,
    frames: int,
    width: int,
    height: int,
    fps: int,
    read_asset: Callable[[str], bytes],
    *,
    audio_bytes: bytes | None = None,
) -> Iterator[Image.Image]:
    """Yield RGBA frames one at a time so 1080p shots stay in O(1) memory."""
    bg = _cover_background(read_asset(spec.background_url), width, height)
    halftone = _halftone_overlay(width, height) if spec.overlay == "halftone" else None
    rms_levels = frame_rms_levels(audio_bytes, frames, fps)
    has_audio_rms = any(level > 1.0 for level in rms_levels)

    # Pre-load & scale sprites keyed by (layer_idx, url).
    ordered_layers = sorted(
        enumerate(spec.layers),
        key=lambda pair: (_SLOT_LAYOUT.get(pair[1].position, (0.5, 0.99, 0.70, 0))[3], pair[0]),
    )
    sprite_cache: dict[tuple[int, str], Image.Image] = {}
    rig_cache: dict[int, PreparedRig] = {}
    for layer_idx, layer in ordered_layers:
        _, _, base_h_ratio, _ = _SLOT_LAYOUT.get(layer.position, (0.5, 0.99, 0.70, 0))
        target_h = max(32, round(height * base_h_ratio * layer.scale))
        if layer.rig:
            rig_cache[layer_idx] = PreparedRig(
                layer.rig, layer.part_motion, target_h, read_asset, flip=layer.flip
            )
            continue
        for url in set(layer.sprites.values()):
            sprite_cache[(layer_idx, url)] = _load_sprite(
                read_asset(url), target_h, flip=layer.flip
            )

    black = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    white = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    rig_mouth_tracks = _rig_mouth_tracks(rms_levels, spec.cues, fps) if rig_cache else {}

    for frame_idx in range(frames):
        t = frame_idx / fps
        canvas = bg.copy()
        for layer_idx, layer in ordered_layers:
            expr, speaking = _active_expression(
                layer.character, layer.default_expression, spec.cues, t
            )
            variant = "base"
            if speaking:
                mouth_open = (
                    rms_levels[frame_idx] >= RMS_OPEN_THRESHOLD
                    if has_audio_rms
                    else ((frame_idx // 3) % 2 == 0)
                )
                if mouth_open and _resolve_sprite_url(layer.sprites, expr, "mouth_open"):
                    variant = "mouth_open"
            else:
                # Periodic natural blink every ~3.2s for 3 frames.
                period = max(24, round(fps * 3.2))
                offset = (layer_idx * 17) % period
                if (frame_idx + offset) % period < 3:
                    if (expr, "eyes_closed") in layer.sprites or (
                        "neutral",
                        "eyes_closed",
                    ) in layer.sprites:
                        variant = "eyes_closed"

            if layer_idx in rig_cache:
                track = rig_mouth_tracks.get(layer.character)
                sprite = rig_cache[layer_idx].frame(t, mouth_open=bool(track and track[frame_idx]))
            else:
                url = _resolve_sprite_url(layer.sprites, expr, variant)
                if url is None:
                    continue
                sprite = sprite_cache[(layer_idx, url)]

            x_ratio, y_ratio, _, _ = _SLOT_LAYOUT.get(layer.position, (0.5, 0.99, 0.70, 0))
            cx = x_ratio * width
            if layer.position not in ("fg_left", "fg_right"):
                is_half_body = (sprite.width / max(1, sprite.height)) >= 0.85
                if layer.anchor == "flush" or (layer.anchor == "auto" and is_half_body):
                    y_ratio = 1.01
                elif layer.anchor == "stand" or (layer.anchor == "auto" and not is_half_body):
                    y_ratio = 0.97
            bottom_y = y_ratio * height

            drawn = sprite
            if not layer.steady:
                # Idle breathing anchored at the bottom edge.
                phase = layer_idx * 1.7
                breath = 1.0 + 0.015 * math.sin(2.0 * math.pi * t / 2.6 + phase)
                spr_w, spr_h = sprite.size
                scaled_h = max(1, round(spr_h * breath))
                if scaled_h != spr_h:
                    drawn = sprite.resize((spr_w, scaled_h), Image.Resampling.BILINEAR)

            # Entrance slide/rise with overshoot.
            if layer.enter != "none" and t < ENTER_SEC:
                progress = ease_out_back(t / ENTER_SEC)
                if layer.enter == "slide_left":
                    cx += (1.0 - progress) * (-0.42 * width)
                elif layer.enter == "slide_right":
                    cx += (1.0 - progress) * (0.42 * width)
                elif layer.enter == "rise":
                    bottom_y += (1.0 - progress) * (0.38 * height)

            if not layer.steady:
                if speaking:
                    bottom_y -= abs(math.sin(2.0 * math.pi * t * 3.2)) * (0.012 * height)
                if expr in ("panic", "angry"):
                    cx += math.sin(frame_idx * 1.9 + layer_idx) * (0.008 * width)
                    bottom_y += math.cos(frame_idx * 2.3 + layer_idx) * (0.004 * height)

            paste_x = round(cx - drawn.width / 2)
            paste_y = round(bottom_y - drawn.height)
            _composite_clipped(canvas, drawn, paste_x, paste_y)

        if halftone is not None:
            canvas.alpha_composite(halftone)

        if spec.transition_in == "fade_black" and t < TRANSITION_SEC:
            alpha = max(0.0, min(1.0, t / TRANSITION_SEC))
            canvas = Image.blend(black, canvas, alpha)
        elif spec.transition_in == "flash" and t < TRANSITION_SEC:
            alpha = max(0.0, min(1.0, t / TRANSITION_SEC))
            canvas = Image.blend(white, canvas, alpha)

        yield canvas


def composite_frames(
    spec: PuppetShotSpec,
    frames: int,
    width: int,
    height: int,
    fps: int,
    read_asset: Callable[[str], bytes],
    *,
    audio_bytes: bytes | None = None,
) -> list[Image.Image]:
    """Generate RGBA frames for a puppet shot (exposed for unit tests & previews)."""
    return list(
        iter_composite_frames(spec, frames, width, height, fps, read_asset, audio_bytes=audio_bytes)
    )


def encode_puppet_segment(
    directory: Path,
    spec: PuppetShotSpec,
    frames: int,
    width: int,
    height: int,
    fps: int,
    caps_filter: str,
    segment: str,
    read_asset: Callable[[str], bytes],
    *,
    audio_bytes: bytes | None = None,
    timeout: int = 180,
) -> None:
    """Composite a puppet shot frame-by-frame and stream raw RGB24 directly to FFmpeg."""
    from app.services.render_media import RenderError

    vf = f"setsar=1,format=yuv420p{caps_filter}"
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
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
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=directory,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RenderError("FFMPEG_UNAVAILABLE") from None

    assert proc.stdin is not None
    assert proc.stderr is not None
    try:
        for frame in iter_composite_frames(
            spec, frames, width, height, fps, read_asset, audio_bytes=audio_bytes
        ):
            try:
                proc.stdin.write(frame.convert("RGB").tobytes())
            except BrokenPipeError:
                break
        proc.stdin.close()
        stderr_data = proc.stderr.read()
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RenderError("RENDER_TIMEOUT") from None
    finally:
        if not proc.stdin.closed:
            proc.stdin.close()
        proc.stderr.close()

    if code != 0:
        detail = stderr_data.decode("utf-8", errors="replace").strip()[-1000:]
        raise RenderError("FFMPEG_FAILED") from RuntimeError(detail)
