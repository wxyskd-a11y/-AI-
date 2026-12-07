"""M7/M9 layered puppet compositor: background + sprites + manga FX + props -> H.264."""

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

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from app.models.rig import PartKeyframe, RigRead
from app.services.fx_library import resolve_custom_fx_bytes, resolve_prop_bytes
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
class PropLayerSpec:
    key: str
    target: str | None = None
    slot: str = "hand"
    offset_x: float = 0.0
    offset_y: float = 0.0
    scale: float = 0.28
    rotation: float = 0.0
    enter: str = "pop"
    motion: str = "none"
    start_sec: float = 0.0
    end_sec: float | None = None
    z_order: str = "front"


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
    action: str = "none"
    fx: tuple[str, ...] = ()
    rig: RigRead | None = None
    part_motion: dict[str, list[PartKeyframe]] = field(default_factory=dict)


@dataclass(frozen=True)
class PuppetShotSpec:
    background_url: str
    layers: tuple[PuppetLayerSpec, ...]
    cues: tuple[PuppetCue, ...]
    transition_in: str = "cut"
    overlay: str = "none"
    props: tuple[PropLayerSpec, ...] = ()
    prop_urls: dict[str, str] = field(default_factory=dict)
    fx_urls: dict[str, str] = field(default_factory=dict)
    library_dir: str = "/data/library"
    fx_mode: str = "all"


def ease_out_back(t: float, overshoot: float = 1.70158) -> float:
    """Smooth deceleration with a subtle overshoot used for sprite/prop entrances."""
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


def _load_sprite(data: bytes, target_height: int, *, flip: bool = False) -> Image.Image:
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


def _load_full_overlay(data: bytes, width: int, height: int) -> Image.Image:
    with Image.open(io.BytesIO(data)) as img:
        return img.convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)


# --------------------------------------------------------------------------- #
# Full-screen procedural manga atmosphere overlays
# --------------------------------------------------------------------------- #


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


@lru_cache(maxsize=12)
def _speed_lines_overlay(width: int, height: int, phase: int) -> Image.Image:
    """Manga radial concentration lines around frame border (leaves center clean)."""
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    cx, cy = width * 0.5, height * 0.48
    outer_r = math.hypot(width, height) * 0.65
    num_rays = 54
    for i in range(num_rays):
        angle = (2.0 * math.pi * i / num_rays) + phase * 0.037
        # Vary inner radius deterministically so rays look hand-drawn and energetic
        jitter = 0.52 + 0.14 * math.sin(i * 3.7 + phase * 1.9)
        rx_in = width * 0.5 * jitter
        ry_in = height * 0.5 * jitter
        x0 = cx + math.cos(angle) * rx_in
        y0 = cy + math.sin(angle) * ry_in
        half_w = 0.011 + 0.008 * abs(math.sin(i * 2.1 + phase))
        x1 = cx + math.cos(angle - half_w) * outer_r
        y1 = cy + math.sin(angle - half_w) * outer_r
        x2 = cx + math.cos(angle + half_w) * outer_r
        y2 = cy + math.sin(angle + half_w) * outer_r
        color = (20, 22, 30, 175) if (i + phase) % 3 != 0 else (255, 255, 255, 165)
        draw.polygon([(x0, y0), (x1, y1), (x2, y2)], fill=color)
    return overlay


@lru_cache(maxsize=4)
def _vignette_overlay(width: int, height: int) -> Image.Image:
    """Dramatic dark cinema vignette for cold/intimidating judgment moments."""
    # Draw at 1/4 resolution and upscale with smooth blur for speed.
    sw, sh = max(64, width // 4), max(64, height // 4)
    mask = Image.new("RGBA", (sw, sh), (8, 10, 18, 210))
    draw = ImageDraw.Draw(mask)
    mx, my = int(sw * 0.14), int(sh * 0.10)
    draw.ellipse((mx, my, sw - mx, sh - my), fill=(8, 10, 18, 0))
    mask = mask.filter(ImageFilter.GaussianBlur(radius=max(6, sw // 12)))
    return mask.resize((width, height), Image.Resampling.BILINEAR)


@lru_cache(maxsize=8)
def _spotlight_overlay(width: int, height: int, target_x_bucket: int) -> Image.Image:
    """Stage spotlight beam illuminating one character while darkening the rest."""
    sw, sh = max(64, width // 4), max(64, height // 4)
    overlay = Image.new("RGBA", (sw, sh), (6, 8, 16, 185))
    draw = ImageDraw.Draw(overlay)
    tx = int(sw * (target_x_bucket / 10.0))
    top_w = max(8, int(sw * 0.06))
    bot_w = max(24, int(sw * 0.25))
    draw.polygon(
        [(tx - top_w, 0), (tx + top_w, 0), (tx + bot_w, sh), (tx - bot_w, sh)],
        fill=(255, 248, 220, 0),
    )
    overlay = overlay.filter(ImageFilter.GaussianBlur(radius=max(5, sw // 18)))
    # Add a gentle warm cone highlight on top
    beam = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(beam)
    bdraw.polygon(
        [(tx - top_w, 0), (tx + top_w, 0), (tx + bot_w, sh), (tx - bot_w, sh)],
        fill=(255, 248, 210, 34),
    )
    beam = beam.filter(ImageFilter.GaussianBlur(radius=max(4, sw // 24)))
    overlay.alpha_composite(beam)
    return overlay.resize((width, height), Image.Resampling.BILINEAR)


@lru_cache(maxsize=6)
def _impact_red_overlay(width: int, height: int, pulse_step: int) -> Image.Image:
    """Pulsing crimson danger/shock vignette around frame edges."""
    sw, sh = max(64, width // 4), max(64, height // 4)
    alpha = 120 + int(65 * abs(math.sin(pulse_step * 0.8)))
    overlay = Image.new("RGBA", (sw, sh), (210, 20, 38, alpha))
    draw = ImageDraw.Draw(overlay)
    mx, my = int(sw * 0.12), int(sh * 0.12)
    draw.ellipse((mx, my, sw - mx, sh - my), fill=(210, 20, 38, 0))
    overlay = overlay.filter(ImageFilter.GaussianBlur(radius=max(6, sw // 14)))
    return overlay.resize((width, height), Image.Resampling.BILINEAR)


def _apply_grayscale_wash(canvas: Image.Image) -> Image.Image:
    """Classic anime 社死/mental-overload desaturated high-contrast wash."""
    rgb = canvas.convert("RGB")
    gray = ImageEnhance.Color(rgb).enhance(0.18)
    gray = ImageEnhance.Contrast(gray).enhance(1.15)
    out = gray.convert("RGBA")
    out.alpha_composite(_vignette_overlay(*canvas.size))
    return out


# --------------------------------------------------------------------------- #
# Per-character procedural manga FX
# --------------------------------------------------------------------------- #


def _draw_char_fx(
    canvas: Image.Image,
    fx_name: str,
    bbox: tuple[int, int, int, int],
    t: float,
    *,
    custom_img: Image.Image | None = None,
) -> None:
    """Draw one animated manga emotion/status icon anchored to a character's bbox."""
    x0, y0, w, h = bbox
    unit = max(24, int(min(w, h) * 0.16))
    # Default anchor: upper-right near head
    ax = x0 + int(w * 0.72)
    ay = max(unit, y0 + int(h * 0.14))

    if custom_img is not None:
        pulse = 1.0 + 0.06 * math.sin(2.0 * math.pi * t * 2.5)
        th = max(24, int(unit * 1.7 * pulse))
        scale = th / max(1, custom_img.height)
        tw = max(24, int(custom_img.width * scale))
        resized = custom_img.resize((tw, th), Image.Resampling.LANCZOS)
        _composite_clipped(canvas, resized, ax - tw // 2, ay - th // 2)
        return

    draw = ImageDraw.Draw(canvas, "RGBA")

    if fx_name == "anger":
        # Classic red anime popping vein cross 💢
        pulse = 1.0 + 0.14 * abs(math.sin(2.0 * math.pi * t * 3.0))
        r = int(unit * 0.52 * pulse)
        gap = max(4, int(r * 0.24))
        lw_out = max(6, int(r * 0.28))
        lw_in = max(3, int(r * 0.15))
        quads = [
            ((ax - r, ay - gap), (ax - gap, ay - gap), (ax - gap, ay - r)),
            ((ax + r, ay - gap), (ax + gap, ay - gap), (ax + gap, ay - r)),
            ((ax - r, ay + gap), (ax - gap, ay + gap), (ax - gap, ay + r)),
            ((ax + r, ay + gap), (ax + gap, ay + gap), (ax + gap, ay + r)),
        ]
        for pts in quads:
            draw.line(pts, fill=(255, 255, 255, 245), width=lw_out, joint="curve")
            draw.line(pts, fill=(235, 38, 48, 255), width=lw_in, joint="curve")

    elif fx_name == "sweat":
        # Glossy blue anime sweat drop sliding smoothly down temple
        drop_y = ay + int(((t * 0.85) % 1.0) * unit * 0.65)
        r = int(unit * 0.36)
        tip = (ax, drop_y - int(r * 1.45))
        left_pt = (ax - r, drop_y + int(r * 0.2))
        right_pt = (ax + r, drop_y + int(r * 0.2))
        draw.polygon([tip, left_pt, right_pt], fill=(74, 188, 255, 240))
        draw.ellipse(
            (ax - r, drop_y - int(r * 0.65), ax + r, drop_y + int(r * 1.1)),
            fill=(74, 188, 255, 240),
            outline=(255, 255, 255, 245),
            width=max(2, r // 6),
        )
        draw.line([tip, left_pt], fill=(255, 255, 255, 245), width=max(2, r // 6))
        draw.line([tip, right_pt], fill=(255, 255, 255, 245), width=max(2, r // 6))
        hl = max(3, r // 3)
        draw.ellipse(
            (ax - r // 2, drop_y - r // 5, ax - r // 2 + hl, drop_y + hl), fill=(255, 255, 255, 235)
        )

    elif fx_name == "shock":
        # Popping yellow/red exclamation + jagged lightning bolts above head
        pop = ease_out_back(min(1.0, t / 0.25))
        sx = x0 + int(w * 0.50)
        sy = max(unit, y0 + int(h * 0.06))
        r = int(unit * 0.72 * (0.92 + 0.08 * math.sin(t * 20.0)) * pop)
        for sign in (-1, 1):
            bx = sx + sign * int(unit * 0.95)
            pts = [
                (bx, sy + r // 2),
                (bx + sign * (r // 2), sy - r // 6),
                (bx + sign * (r // 6), sy - r // 6),
                (bx + sign * int(r * 0.7), sy - r),
            ]
            draw.line(pts, fill=(255, 255, 255, 245), width=max(7, r // 4))
            draw.line(pts, fill=(250, 204, 21, 255), width=max(4, r // 7))
        # Center exclamation bar + dot
        draw.rounded_rectangle(
            (sx - r // 5, sy - r, sx + r // 5, sy - r // 6),
            radius=max(3, r // 8),
            fill=(239, 68, 68, 255),
            outline=(255, 255, 255, 255),
            width=max(3, r // 10),
        )
        draw.ellipse(
            (sx - r // 5, sy, sx + r // 5, sy + int(r * 0.4)),
            fill=(239, 68, 68, 255),
            outline=(255, 255, 255, 255),
            width=max(3, r // 10),
        )

    elif fx_name == "sparkle":
        # Four-point twinkling golden anime stars around shoulders/head
        spots = [
            (x0 + int(w * 0.20), y0 + int(h * 0.14), 0.0),
            (x0 + int(w * 0.80), y0 + int(h * 0.18), 1.3),
            (x0 + int(w * 0.16), y0 + int(h * 0.42), 2.5),
            (x0 + int(w * 0.84), y0 + int(h * 0.38), 3.7),
        ]
        for sx, sy, phase in spots:
            twinkle = 0.55 + 0.45 * abs(math.sin(2.0 * math.pi * t * 1.4 + phase))
            r = max(6, int(unit * 0.50 * twinkle))
            inner = max(2, int(r * 0.24))
            star = [
                (sx, sy - r),
                (sx + inner, sy - inner),
                (sx + r, sy),
                (sx + inner, sy + inner),
                (sx, sy + r),
                (sx - inner, sy + inner),
                (sx - r, sy),
                (sx - inner, sy - inner),
            ]
            draw.polygon(star, fill=(255, 245, 160, 245), outline=(245, 158, 11, 240))

    elif fx_name == "gloom":
        # Classic vertical purple/navy anime depression lines descending over head
        gx0 = x0 + int(w * 0.22)
        gx1 = x0 + int(w * 0.78)
        top_y = max(4, y0 - int(unit * 0.25))
        slide = int(((t * 0.45) % 1.0) * unit * 0.35)
        cols = 7
        for i in range(cols):
            lx = gx0 + int((gx1 - gx0) * i / max(1, cols - 1))
            seg_h = int(unit * (1.25 + 0.35 * math.sin(i * 1.9)))
            lw = max(3, unit // 14)
            draw.line(
                (lx, top_y + slide, lx, top_y + slide + seg_h), fill=(55, 48, 107, 215), width=lw
            )

    elif fx_name == "question":
        # Bouncing golden comic question mark above head
        bob = int(math.sin(2.0 * math.pi * t * 2.2) * unit * 0.14)
        qx = ax
        qy = ay + bob
        r = int(unit * 0.46)
        draw.arc(
            (qx - r, qy - r, qx + r, qy + r // 2),
            start=190,
            end=35,
            fill=(255, 255, 255, 250),
            width=max(8, r // 2),
        )
        draw.arc(
            (qx - r, qy - r, qx + r, qy + r // 2),
            start=190,
            end=35,
            fill=(250, 204, 21, 255),
            width=max(5, r // 3),
        )
        draw.line(
            (qx, qy + r // 5, qx, qy + int(r * 0.75)),
            fill=(255, 255, 255, 250),
            width=max(8, r // 2),
        )
        draw.line(
            (qx, qy + r // 5, qx, qy + int(r * 0.75)),
            fill=(250, 204, 21, 255),
            width=max(5, r // 3),
        )
        dot_r = max(4, r // 4)
        draw.ellipse(
            (qx - dot_r, qy + r, qx + dot_r, qy + r + dot_r * 2),
            fill=(250, 204, 21, 255),
            outline=(255, 255, 255, 250),
            width=max(2, dot_r // 2),
        )

    elif fx_name == "heart":
        # Floating pink anime hearts rising beside head
        for idx in range(2):
            phase = (t * 0.7 + idx * 0.5) % 1.0
            hx = ax + (idx * 2 - 1) * int(unit * 0.35)
            hy = ay - int(phase * unit * 0.85)
            alpha = int(240 * (1.0 - phase * 0.6))
            r = max(6, int(unit * 0.28 * (0.85 + 0.3 * phase)))
            draw.ellipse((hx - r, hy - r // 2, hx, hy + r // 2), fill=(244, 114, 182, alpha))
            draw.ellipse((hx, hy - r // 2, hx + r, hy + r // 2), fill=(244, 114, 182, alpha))
            draw.polygon(
                [(hx - r, hy), (hx + r, hy), (hx, hy + int(r * 1.25))], fill=(244, 114, 182, alpha)
            )


def _apply_sprite_action(
    drawn: Image.Image,
    action: str,
    t: float,
    total_sec: float,
    cx: float,
    bottom_y: float,
    width: int,
    height: int,
) -> tuple[Image.Image, float, float]:
    """Apply expressive dynamic-comic sprite motion (spin, dash, lie_down, kneel, etc.)."""
    if not action or action == "none":
        return drawn, cx, bottom_y

    if action == "spin":
        # Excited rapid 360-degree spin around sprite center
        angle = (t * 480.0) % 360.0
        center_y = bottom_y - drawn.height / 2.0
        rotated = drawn.rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
        return rotated, cx, center_y + rotated.height / 2.0

    if action == "wobble_spin":
        angle = 20.0 * math.sin(2.0 * math.pi * t * 3.0)
        center_y = bottom_y - drawn.height / 2.0
        rotated = drawn.rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
        return rotated, cx, center_y + rotated.height / 2.0

    if action == "dash":
        # Fast frantic side-to-side running across the stage
        phase = 2.0 * math.pi * t * 1.65
        dx = math.sin(phase) * (0.28 * width)
        vel = math.cos(phase)
        lean = 12.0 if vel >= 0 else -12.0
        hop = abs(math.sin(phase * 2.0)) * (0.035 * height)
        img = drawn if vel >= 0 else drawn.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        rotated = img.rotate(-lean, expand=True, resample=Image.Resampling.BICUBIC)
        return rotated, cx + dx, bottom_y - hop

    if action == "run_away":
        # Lean forward and zoom rapidly off-screen to the right
        span = max(0.9, min(total_sec * 0.75, 2.2))
        prog = min(1.3, (t / span) ** 1.55)
        dx = prog * (width * 1.05)
        hop = abs(math.sin(2.0 * math.pi * t * 4.5)) * (0.045 * height)
        rotated = drawn.rotate(-16.0, expand=True, resample=Image.Resampling.BICUBIC)
        return rotated, cx + dx, bottom_y - hop

    if action == "lie_down":
        # Tip over 90 degrees horizontally onto the ground (kneel-collapse / flat defeat)
        p = ease_out_back(min(1.0, t / 0.35), overshoot=0.6)
        angle = 90.0 * max(0.0, min(1.05, p))
        rotated = drawn.rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
        floor_y = min(height * 0.97, bottom_y + (height * 0.04) * min(1.0, p))
        return rotated, cx, floor_y

    if action == "kneel":
        # Drop lower onto knees with a pleading forward tilt
        p = min(1.0, t / 0.30)
        angle = 16.0 * p
        rotated = drawn.rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
        return rotated, cx, bottom_y + (0.16 * height) * p

    if action == "hop":
        hop = abs(math.sin(2.0 * math.pi * t * 2.6)) * (0.09 * height)
        return drawn, cx, bottom_y - hop

    if action == "nod":
        angle = 7.0 * abs(math.sin(2.0 * math.pi * t * 2.4))
        bob = abs(math.sin(2.0 * math.pi * t * 2.4)) * (0.018 * height)
        rotated = drawn.rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
        return rotated, cx, bottom_y + bob

    if action == "shake_head":
        dx = math.sin(2.0 * math.pi * t * 6.5) * (0.025 * width)
        return drawn, cx + dx, bottom_y

    return drawn, cx, bottom_y


def _apply_gloom_tint(sprite: Image.Image) -> Image.Image:
    """Slightly darken & cool-tint a character sprite when ``gloom`` FX is active."""
    alpha = sprite.getchannel("A")
    rgb = sprite.convert("RGB")
    toned = ImageEnhance.Color(rgb).enhance(0.52)
    toned = ImageEnhance.Brightness(toned).enhance(0.82)
    out = toned.convert("RGBA")
    out.putalpha(alpha)
    return out


# --------------------------------------------------------------------------- #
# Props positioning & entrance animation
# --------------------------------------------------------------------------- #


def _prop_anchor_xy(
    prop: PropLayerSpec,
    width: int,
    height: int,
    char_boxes: dict[str, tuple[int, int, int, int]],
) -> tuple[float, float]:
    if prop.target and prop.target in char_boxes:
        x0, y0, w, h = char_boxes[prop.target]
        anchors = {
            "head": (x0 + w * 0.50, y0 + h * 0.08),
            "eyes": (x0 + w * 0.50, y0 + h * 0.21),
            "hand": (x0 + w * 0.74, y0 + h * 0.52),
            "side_left": (x0 + w * 0.14, y0 + h * 0.50),
            "side_right": (x0 + w * 0.86, y0 + h * 0.50),
            "foreground": (x0 + w * 0.50, y0 + h * 0.76),
            "center": (x0 + w * 0.50, y0 + h * 0.45),
        }
        bx, by = anchors.get(prop.slot, anchors["hand"])
    else:
        screen_anchors = {
            "head": (width * 0.50, height * 0.20),
            "eyes": (width * 0.50, height * 0.30),
            "hand": (width * 0.50, height * 0.56),
            "side_left": (width * 0.20, height * 0.62),
            "side_right": (width * 0.80, height * 0.62),
            "foreground": (width * 0.50, height * 0.78),
            "center": (width * 0.50, height * 0.50),
        }
        bx, by = screen_anchors.get(prop.slot, screen_anchors["center"])
    return bx + prop.offset_x * width, by + prop.offset_y * height


def _render_props_pass(
    canvas: Image.Image,
    props: tuple[PropLayerSpec, ...],
    z_filter: str,
    t: float,
    width: int,
    height: int,
    char_boxes: dict[str, tuple[int, int, int, int]],
    prop_images: dict[int, Image.Image],
) -> None:
    for idx, prop in enumerate(props):
        if prop.z_order != z_filter:
            continue
        if t < prop.start_sec or (prop.end_sec is not None and t > prop.end_sec):
            continue
        base_img = prop_images.get(idx)
        if base_img is None:
            continue
        if prop.slot == "fullscreen":
            img = base_img
            local_t = max(0.0, t - prop.start_sec)
            if prop.motion == "pulse":
                sc = 1.0 + 0.03 * math.sin(2.0 * math.pi * local_t * 2.5)
                nw, nh = max(4, round(img.width * sc)), max(4, round(img.height * sc))
                img = img.resize((nw, nh), Image.Resampling.BILINEAR)
            dx = round((width - img.width) / 2)
            dy = round((height - img.height) / 2)
            if prop.motion == "shake":
                dx += round(math.sin(2.0 * math.pi * local_t * 14.0) * (width * 0.008))
                dy += round(math.cos(2.0 * math.pi * local_t * 11.0) * (height * 0.008))
            _composite_clipped(canvas, img, dx, dy)
            continue

        cx, cy = _prop_anchor_xy(prop, width, height, char_boxes)
        local_t = max(0.0, t - prop.start_sec)
        img = base_img
        if prop.enter != "none" and local_t < ENTER_SEC:
            p = ease_out_back(local_t / ENTER_SEC)
            if prop.enter == "pop":
                sc = max(0.08, p)
                nw, nh = max(4, round(img.width * sc)), max(4, round(img.height * sc))
                img = img.resize((nw, nh), Image.Resampling.BILINEAR)
            elif prop.enter == "drop":
                cy = cy - (1.0 - p) * (height * 0.52)
            elif prop.enter == "slide_left":
                cx = cx - (1.0 - p) * (width * 0.38)
            elif prop.enter == "slide_right":
                cx = cx + (1.0 - p) * (width * 0.38)
            elif prop.enter == "slide_up":
                cy = cy + (1.0 - p) * (height * 0.35)
        if prop.motion == "pulse":
            sc = 1.0 + 0.10 * math.sin(2.0 * math.pi * local_t * 2.8)
            nw, nh = max(4, round(img.width * sc)), max(4, round(img.height * sc))
            img = img.resize((nw, nh), Image.Resampling.BILINEAR)
        elif prop.motion == "float":
            cy += math.sin(2.0 * math.pi * local_t * 1.4) * (height * 0.022)
        elif prop.motion == "shake":
            cx += math.sin(2.0 * math.pi * local_t * 14.0) * (width * 0.008)
            cy += math.cos(2.0 * math.pi * local_t * 11.0) * (height * 0.006)
        elif prop.motion == "spin":
            ang = (local_t * 360.0) % 360.0
            img = img.rotate(-ang, expand=True, resample=Image.Resampling.BICUBIC)
        _composite_clipped(canvas, img, round(cx - img.width / 2), round(cy - img.height / 2))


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
    rms_levels = frame_rms_levels(audio_bytes, frames, fps)
    has_audio_rms = any(level > 1.0 for level in rms_levels)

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

    # Pre-load unified stickers/props (project -> local library -> optional built-in)
    custom_only = (spec.fx_mode or "all") == "custom_only"
    unified_project_urls = {**spec.fx_urls, **spec.prop_urls}
    prop_images: dict[int, Image.Image] = {}
    for idx, prop in enumerate(spec.props):
        raw = resolve_prop_bytes(
            prop.key,
            project_prop_urls=unified_project_urls,
            read_asset=read_asset,
            library_dir=spec.library_dir,
            allow_builtin=not custom_only,
        )
        if raw is None:
            continue
        if prop.slot == "fullscreen":
            pimg = _load_full_overlay(raw, width, height)
        else:
            target_h = max(24, round(height * prop.scale))
            pimg = _load_sprite(raw, target_h, flip=False)
            if abs(prop.rotation) > 0.1:
                pimg = pimg.rotate(-prop.rotation, expand=True, resample=Image.Resampling.BICUBIC)
        prop_images[idx] = pimg

    # Pre-load custom FX (for non-built-in overlay or character FX names)
    custom_char_fx: dict[str, Image.Image] = {}
    for _, layer in ordered_layers:
        for fx_name in layer.fx:
            if fx_name in custom_char_fx:
                continue
            raw_fx = resolve_custom_fx_bytes(
                fx_name,
                project_fx_urls=unified_project_urls,
                read_asset=read_asset,
                library_dir=spec.library_dir,
            )
            if raw_fx is not None:
                with Image.open(io.BytesIO(raw_fx)) as img:
                    custom_char_fx[fx_name] = img.convert("RGBA")

    custom_overlay_img: Image.Image | None = None
    overlay_name = (spec.overlay or "none").strip()
    if overlay_name and overlay_name != "none":
        raw_ov = resolve_custom_fx_bytes(
            overlay_name,
            project_fx_urls=unified_project_urls,
            read_asset=read_asset,
            library_dir=spec.library_dir,
        )
        if raw_ov is not None:
            custom_overlay_img = _load_full_overlay(raw_ov, width, height)

    black = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    white = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    rig_mouth_tracks = _rig_mouth_tracks(rms_levels, spec.cues, fps) if rig_cache else {}
    total_sec = frames / max(1, fps)

    for frame_idx in range(frames):
        t = frame_idx / fps
        canvas = bg.copy()

        # Pass 1: compute character layout before compositing back/front props.
        char_boxes: dict[str, tuple[int, int, int, int]] = {}
        char_draw_queue: list[tuple[PuppetLayerSpec, Image.Image, int, int]] = []
        active_speaker_x: float | None = None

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
                phase = layer_idx * 1.7
                breath = 1.0 + 0.010 * math.sin(2.0 * math.pi * t / 2.8 + phase)
                spr_w, spr_h = sprite.size
                scaled_h = max(1, round(spr_h * breath))
                if scaled_h != spr_h:
                    drawn = sprite.resize((spr_w, scaled_h), Image.Resampling.BILINEAR)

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
                    bottom_y -= abs(math.sin(2.0 * math.pi * t * 2.8)) * (0.006 * height)
                if expr in ("panic", "angry"):
                    cx += math.sin(frame_idx * 1.6 + layer_idx) * (0.0025 * width)
                    bottom_y += math.cos(frame_idx * 2.0 + layer_idx) * (0.0018 * height)

            if layer.action and layer.action != "none":
                drawn, cx, bottom_y = _apply_sprite_action(
                    drawn, layer.action, t, total_sec, cx, bottom_y, width, height
                )

            if not custom_only and "gloom" in layer.fx:
                drawn = _apply_gloom_tint(drawn)

            paste_x = round(cx - drawn.width / 2)
            paste_y = round(bottom_y - drawn.height)
            char_boxes[layer.character] = (paste_x, paste_y, drawn.width, drawn.height)
            char_draw_queue.append((layer, drawn, paste_x, paste_y))
            if speaking:
                active_speaker_x = cx

        # Back props (behind characters, e.g. stacked Karltons behind Morpheus)
        if spec.props:
            _render_props_pass(
                canvas, spec.props, "back", t, width, height, char_boxes, prop_images
            )

        # Draw character sprites
        for _layer, drawn, paste_x, paste_y in char_draw_queue:
            _composite_clipped(canvas, drawn, paste_x, paste_y)

        # Front props (in front of characters, e.g. sunglasses / red-stamped dossier)
        if spec.props:
            _render_props_pass(
                canvas, spec.props, "front", t, width, height, char_boxes, prop_images
            )

        # Per-character emotion/manga FX
        for layer, _drawn, _px, _py in char_draw_queue:
            bbox = char_boxes.get(layer.character)
            if not bbox or not layer.fx:
                continue
            for fx_name in layer.fx:
                cimg = custom_char_fx.get(fx_name)
                if custom_only and cimg is None:
                    continue
                _draw_char_fx(
                    canvas,
                    fx_name,
                    bbox,
                    t,
                    custom_img=cimg,
                )

        # Full-screen atmosphere / gag overlay
        if custom_overlay_img is not None:
            canvas.alpha_composite(custom_overlay_img)
        elif not custom_only:
            if overlay_name == "halftone":
                canvas.alpha_composite(_halftone_overlay(width, height))
            elif overlay_name == "speed_lines":
                canvas.alpha_composite(_speed_lines_overlay(width, height, (frame_idx // 2) % 8))
            elif overlay_name == "vignette":
                canvas.alpha_composite(_vignette_overlay(width, height))
            elif overlay_name == "spotlight":
                focus_x = active_speaker_x if active_speaker_x is not None else width * 0.5
                bucket = max(2, min(8, round(10.0 * focus_x / max(1, width))))
                canvas.alpha_composite(_spotlight_overlay(width, height, bucket))
            elif overlay_name == "grayscale":
                canvas = _apply_grayscale_wash(canvas)
            elif overlay_name == "impact_red":
                canvas.alpha_composite(_impact_red_overlay(width, height, (frame_idx // 3) % 6))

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
