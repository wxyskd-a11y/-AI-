"""Pure-stdlib PNG encoder and PNG/JPEG/WEBP header inspector (no Pillow needed)."""

from __future__ import annotations

import hashlib
import struct
import zlib

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ALLOWED_CONTENT_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}

_JPEG_SOF_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


def ext_for_content_type(content_type: str) -> str:
    ext = ALLOWED_CONTENT_TYPES.get(content_type)
    if ext is None:
        raise ValueError(f"不支持的图片类型：{content_type}")
    return ext


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def make_png(width: int, height: int, seed_text: str) -> bytes:
    """Create a valid, deterministic RGB PNG image using only the standard library."""
    if width <= 0 or height <= 0:
        raise ValueError("图片宽高必须大于 0")
    digest = hashlib.sha256(seed_text.encode("utf-8")).digest()
    bg_r, bg_g, bg_b = 24 + (digest[0] % 80), 28 + (digest[1] % 80), 36 + (digest[2] % 90)
    fg_r, fg_g, fg_b = 120 + (digest[3] % 120), 120 + (digest[4] % 120), 120 + (digest[5] % 120)

    # Compose two clean horizontal bands plus a centered accent bar so every seed is distinct.
    band_top = height // 3
    band_bottom = (height * 2) // 3
    x_left = width // 4
    x_right = (width * 3) // 4

    bg_row = b"\x00" + bytes((bg_r, bg_g, bg_b)) * width
    accent_row = (
        b"\x00"
        + bytes((bg_r, bg_g, bg_b)) * x_left
        + bytes((fg_r, fg_g, fg_b)) * max(1, x_right - x_left)
        + bytes((bg_r, bg_g, bg_b)) * max(0, width - max(x_right, x_left + 1))
    )
    raw = bytearray()
    for y in range(height):
        raw.extend(accent_row if band_top <= y < band_bottom else bg_row)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _parse_png(data: bytes) -> tuple[str, int, int]:
    if len(data) < 24 or data[12:16] != b"IHDR":
        raise ValueError("PNG 文件头损坏")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise ValueError("PNG 图片尺寸非法")
    return "image/png", width, height


def _parse_jpeg(data: bytes) -> tuple[str, int, int]:
    pos = 2
    length = len(data)
    while pos + 1 < length:
        while pos < length and data[pos] == 0xFF:
            pos += 1
        if pos >= length:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > length:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > length:
            raise ValueError("JPEG 数据段损坏")
        if marker in _JPEG_SOF_MARKERS:
            if seg_len < 7:
                raise ValueError("JPEG SOF 段长度不足")
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            if width <= 0 or height <= 0:
                raise ValueError("JPEG 图片尺寸非法")
            return "image/jpeg", width, height
        pos += seg_len
    raise ValueError("无法解析 JPEG 尺寸")


def _parse_webp(data: bytes) -> tuple[str, int, int]:
    if len(data) < 30:
        raise ValueError("WEBP 文件头损坏")
    chunk = data[12:16]
    if chunk == b"VP8X":
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return "image/webp", width, height
    if chunk == b"VP8 ":
        if data[23:26] != b"\x9d\x01\x2a":
            raise ValueError("WEBP VP8 帧头损坏")
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        if width <= 0 or height <= 0:
            raise ValueError("WEBP 图片尺寸非法")
        return "image/webp", width, height
    if chunk == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            raise ValueError("WEBP VP8L 帧头损坏")
        bits = struct.unpack("<I", data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return "image/webp", width, height
    raise ValueError("不支持的 WEBP 子格式")


def parse_image_info(data: bytes) -> tuple[str, int, int]:
    """Validate magic bytes and return ``(content_type, width, height)``."""
    if not data:
        raise ValueError("图片内容不能为空")
    if data.startswith(PNG_SIGNATURE):
        return _parse_png(data)
    if data.startswith(b"\xff\xd8"):
        return _parse_jpeg(data)
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _parse_webp(data)
    raise ValueError("仅支持有效的 PNG、JPEG 或 WEBP 图片")


__all__ = [
    "ALLOWED_CONTENT_TYPES",
    "PNG_SIGNATURE",
    "ext_for_content_type",
    "make_png",
    "parse_image_info",
]
