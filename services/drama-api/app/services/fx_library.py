"""Reusable prop & custom FX library (project MinIO assets + local drop-in folder + built-ins)."""

from __future__ import annotations

import io
import math
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw

ALLOWED_LIBRARY_EXTS = (".png", ".webp", ".jpg", ".jpeg")

BUILTIN_CHAR_FX: tuple[str, ...] = (
    "anger",
    "sweat",
    "shock",
    "sparkle",
    "gloom",
    "question",
    "heart",
)

BUILTIN_OVERLAYS: tuple[str, ...] = (
    "none",
    "halftone",
    "speed_lines",
    "spotlight",
    "grayscale",
    "vignette",
    "impact_red",
)

BUILTIN_PROPS: tuple[str, ...] = (
    "墨镜",
    "红章档案",
    "平板",
    "薯片",
    "问号牌",
    "麦克风",
    "卡尔顿",
)


def _safe_stem(key: str) -> str | None:
    clean = (key or "").strip()
    if not clean or len(clean) > 60:
        return None
    if "/" in clean or "\\" in clean or ".." in clean or clean.startswith("."):
        return None
    return clean


def list_local_library(library_dir: str | Path) -> dict[str, list[str]]:
    """Return sorted stems of user-dropped PNG/WEBP assets in ``stickers/``, ``props/``, ``fx/``."""
    root = Path(library_dir)
    out: dict[str, list[str]] = {"stickers": [], "props": [], "fx": []}
    all_stickers: set[str] = set()
    for bucket in ("stickers", "props", "fx"):
        folder = root / bucket
        if not folder.is_dir():
            continue
        names: set[str] = set()
        for entry in folder.iterdir():
            if entry.is_file() and entry.suffix.lower() in ALLOWED_LIBRARY_EXTS:
                names.add(entry.stem)
                all_stickers.add(entry.stem)
        out[bucket] = sorted(names)
    out["stickers"] = sorted(all_stickers)
    return out


def find_local_asset(library_dir: str | Path, bucket: str, key: str) -> Path | None:
    stem = _safe_stem(key)
    if not stem:
        return None
    folder = Path(library_dir) / bucket
    if not folder.is_dir():
        return None
    for ext in ALLOWED_LIBRARY_EXTS:
        candidate = folder / f"{stem}{ext}"
        if candidate.is_file():
            return candidate
    # Case-insensitive fallback for ASCII stems
    lower = stem.lower()
    for entry in folder.iterdir():
        if (
            entry.is_file()
            and entry.suffix.lower() in ALLOWED_LIBRARY_EXTS
            and entry.stem.lower() == lower
        ):
            return entry
    return None


def find_local_sticker(
    library_dir: str | Path, key: str, *, prefer: tuple[str, ...] = ("stickers", "props", "fx")
) -> Path | None:
    """Search unified ``stickers/`` first, then legacy ``props/`` and ``fx/`` folders."""
    for bucket in prefer:
        hit = find_local_asset(library_dir, bucket, key)
        if hit is not None:
            return hit
    return None


@lru_cache(maxsize=16)
def render_builtin_prop_png(key: str) -> bytes | None:
    """Synthesize a crisp transparent-background starter prop PNG using Pillow."""
    clean = (key or "").strip()
    aliases = {
        "sunglasses": "墨镜",
        "dossier": "红章档案",
        "file": "红章档案",
        "档案": "红章档案",
        "档案袋": "红章档案",
        "tablet": "平板",
        "ipad": "平板",
        "chips": "薯片",
        "薯片袋": "薯片",
        "sign": "问号牌",
        "mic": "麦克风",
        "karlton": "卡尔顿",
    }
    canonical = aliases.get(clean.lower(), aliases.get(clean, clean))
    if canonical not in BUILTIN_PROPS:
        return None

    size = 384
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if canonical == "墨镜":
        # Classic MLG / anime pixel-sleek sunglasses
        draw.rounded_rectangle(
            (28, 130, 178, 224),
            radius=18,
            fill=(18, 20, 26, 250),
            outline=(245, 248, 255, 255),
            width=8,
        )
        draw.rounded_rectangle(
            (206, 130, 356, 224),
            radius=18,
            fill=(18, 20, 26, 250),
            outline=(245, 248, 255, 255),
            width=8,
        )
        draw.rectangle((172, 154, 212, 176), fill=(25, 28, 36, 255))
        draw.polygon([(52, 146), (86, 146), (62, 206), (42, 206)], fill=(255, 255, 255, 190))
        draw.polygon([(102, 146), (118, 146), (94, 206), (80, 206)], fill=(255, 255, 255, 150))
        draw.polygon([(230, 146), (264, 146), (240, 206), (220, 206)], fill=(255, 255, 255, 190))
        draw.polygon([(280, 146), (296, 146), (272, 206), (258, 206)], fill=(255, 255, 255, 150))
    elif canonical == "红章档案":
        # Kraft dossier folder with bright crimson confidential stamp
        draw.rounded_rectangle(
            (62, 54, 326, 344),
            radius=16,
            fill=(224, 194, 138, 255),
            outline=(92, 64, 34, 255),
            width=8,
        )
        draw.rounded_rectangle(
            (62, 34, 190, 82),
            radius=12,
            fill=(210, 178, 120, 255),
            outline=(92, 64, 34, 255),
            width=8,
        )
        draw.rectangle(
            (86, 102, 302, 318), fill=(250, 245, 232, 255), outline=(140, 112, 74, 255), width=4
        )
        for y in (132, 162, 192, 222, 252):
            draw.line((108, y, 278, y), fill=(90, 96, 110, 210), width=6)
        # Red stamp ring + diagonal bar
        draw.ellipse((182, 198, 294, 310), outline=(220, 38, 38, 245), width=10)
        draw.ellipse((196, 212, 280, 296), outline=(220, 38, 38, 210), width=4)
        draw.line((202, 254, 274, 254), fill=(220, 38, 38, 245), width=12)
    elif canonical == "平板":
        # Rhodes terminal tablet with glowing purple/crimson Mujica screen
        draw.rounded_rectangle(
            (36, 72, 348, 312),
            radius=24,
            fill=(30, 35, 48, 255),
            outline=(190, 210, 235, 255),
            width=8,
        )
        draw.rounded_rectangle((58, 94, 326, 290), radius=12, fill=(38, 18, 56, 255))
        # Dramatic crimson play triangle + waveform bars
        draw.polygon(
            [(164, 146), (164, 236), (240, 191)],
            fill=(239, 68, 68, 245),
            outline=(255, 228, 230, 255),
        )
        for idx, h in enumerate((26, 48, 34, 62, 42, 54, 28)):
            x0 = 86 + idx * 32
            draw.rectangle((x0, 272 - h, x0 + 16, 272), fill=(192, 132, 252, 220))
    elif canonical == "薯片":
        # Puffy golden-red snack bag
        draw.polygon(
            [(94, 52), (290, 52), (312, 336), (72, 336)],
            fill=(234, 88, 12, 255),
            outline=(124, 45, 18, 255),
        )
        draw.rectangle(
            (86, 44, 298, 76), fill=(250, 204, 21, 255), outline=(124, 45, 18, 255), width=6
        )
        draw.rectangle(
            (70, 312, 314, 344), fill=(250, 204, 21, 255), outline=(124, 45, 18, 255), width=6
        )
        draw.ellipse(
            (116, 122, 268, 256), fill=(254, 240, 138, 255), outline=(217, 119, 6, 255), width=8
        )
        draw.ellipse((150, 152, 238, 224), fill=(245, 158, 11, 255))
    elif canonical == "问号牌":
        # Wooden paddle sign with bold comic question mark
        draw.rectangle(
            (174, 240, 210, 360), fill=(180, 130, 82, 255), outline=(92, 62, 34, 255), width=6
        )
        draw.rounded_rectangle(
            (64, 36, 320, 254),
            radius=24,
            fill=(254, 249, 195, 255),
            outline=(180, 83, 9, 255),
            width=10,
        )
        draw.arc((134, 68, 250, 168), start=190, end=25, fill=(220, 38, 38, 255), width=22)
        draw.line((192, 148, 192, 184), fill=(220, 38, 38, 255), width=22)
        draw.ellipse((178, 198, 206, 226), fill=(220, 38, 38, 255))
    elif canonical == "麦克风":
        draw.polygon(
            [(142, 178), (242, 178), (218, 346), (166, 346)],
            fill=(51, 65, 85, 255),
            outline=(226, 232, 240, 255),
        )
        draw.ellipse(
            (118, 42, 266, 196), fill=(148, 163, 184, 255), outline=(30, 41, 59, 255), width=8
        )
        for y in (84, 118, 152):
            draw.line((124, y, 260, y), fill=(51, 65, 85, 255), width=6)
    elif canonical == "卡尔顿":
        # Cute round white-gray plush creature silhouette (fallback if PRTS sprite not provided)
        draw.ellipse(
            (68, 84, 316, 328), fill=(238, 240, 246, 255), outline=(71, 85, 105, 255), width=10
        )
        draw.ellipse(
            (98, 44, 158, 126), fill=(226, 232, 240, 255), outline=(71, 85, 105, 255), width=8
        )
        draw.ellipse(
            (226, 44, 286, 126), fill=(226, 232, 240, 255), outline=(71, 85, 105, 255), width=8
        )
        # Deadpan / exhausted eyes (fitting the 100x Mujica meme!)
        draw.ellipse((134, 168, 164, 198), fill=(30, 41, 59, 255))
        draw.ellipse((220, 168, 250, 198), fill=(30, 41, 59, 255))
        draw.arc((166, 214, 218, 252), start=190, end=350, fill=(71, 85, 105, 255), width=7)
        for angle in (0, 60, 120):
            rad = math.radians(angle)
            dx, dy = int(12 * math.cos(rad)), int(12 * math.sin(rad))
            draw.ellipse((104 + dx, 214 + dy, 114 + dx, 224 + dy), fill=(244, 114, 182, 130))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def resolve_sticker_bytes(
    key: str,
    *,
    project_urls: dict[str, str],
    read_asset: Callable[[str], bytes],
    library_dir: str | Path,
    prefer: tuple[str, ...] = ("stickers", "props", "fx"),
    allow_builtin: bool = False,
) -> bytes | None:
    """Resolve a unified prop/FX sticker: project upload -> local library -> optional built-in."""
    clean = (key or "").strip()
    if not clean:
        return None
    url = project_urls.get(clean) or project_urls.get(clean.lower())
    if url:
        return read_asset(url)
    local_file = find_local_sticker(library_dir, clean, prefer=prefer)
    if local_file is not None:
        return local_file.read_bytes()
    if allow_builtin:
        return render_builtin_prop_png(clean)
    return None


def resolve_prop_bytes(
    key: str,
    *,
    project_prop_urls: dict[str, str],
    read_asset: Callable[[str], bytes],
    library_dir: str | Path,
    allow_builtin: bool = True,
) -> bytes | None:
    return resolve_sticker_bytes(
        key,
        project_urls=project_prop_urls,
        read_asset=read_asset,
        library_dir=library_dir,
        prefer=("stickers", "props", "fx"),
        allow_builtin=allow_builtin,
    )


def resolve_custom_fx_bytes(
    key: str,
    *,
    project_fx_urls: dict[str, str],
    read_asset: Callable[[str], bytes],
    library_dir: str | Path,
) -> bytes | None:
    return resolve_sticker_bytes(
        key,
        project_urls=project_fx_urls,
        read_asset=read_asset,
        library_dir=library_dir,
        prefer=("stickers", "fx", "props"),
        allow_builtin=False,
    )


__all__ = [
    "BUILTIN_CHAR_FX",
    "BUILTIN_OVERLAYS",
    "BUILTIN_PROPS",
    "find_local_asset",
    "find_local_sticker",
    "list_local_library",
    "render_builtin_prop_png",
    "resolve_custom_fx_bytes",
    "resolve_prop_bytes",
    "resolve_sticker_bytes",
]
