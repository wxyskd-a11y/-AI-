"""Sprite background removal (via local rembg CLI) and white sticker outline post-processing."""

from __future__ import annotations

import io
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from PIL import Image, ImageFilter


class CutoutError(RuntimeError):
    """Raised when automated background removal fails."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class CutoutProvider(Protocol):
    def remove_background(self, data: bytes) -> bytes: ...


class RembgCliCutout:
    """Invoke an external ``rembg`` executable (matching ``rembg i -m isnet-anime in out``)."""

    def __init__(
        self,
        binary: str | None = None,
        model: str = "isnet-anime",
        timeout_sec: int = 120,
    ) -> None:
        self.binary = binary
        self.model = model
        self.timeout_sec = timeout_sec

    def _resolve_binary(self) -> str:
        if self.binary:
            return self.binary
        found = shutil.which("rembg")
        if found:
            return found
        raise CutoutError(
            "REMBG_UNAVAILABLE",
            "未配置 REMBG_BIN 且 PATH 中找不到 rembg，请设置 REMBG_BIN 指向 rembg 可执行文件",
        )

    def remove_background(self, data: bytes) -> bytes:
        exe = self._resolve_binary()
        with TemporaryDirectory(prefix="drama-rembg-") as workdir:
            root = Path(workdir)
            src = root / "input.img"
            dst = root / "output.png"
            src.write_bytes(data)
            try:
                subprocess.run(
                    [exe, "i", "-m", self.model, str(src), str(dst)],
                    capture_output=True,
                    check=True,
                    timeout=self.timeout_sec,
                )
            except FileNotFoundError:
                raise CutoutError("REMBG_UNAVAILABLE", f"找不到 rembg 可执行文件：{exe}") from None
            except subprocess.TimeoutExpired:
                raise CutoutError(
                    "REMBG_TIMEOUT", f"rembg 抠图超时（>{self.timeout_sec}s）"
                ) from None
            except subprocess.CalledProcessError as exc:
                detail = exc.stderr.decode("utf-8", errors="replace").strip()[-400:]
                raise CutoutError("REMBG_FAILED", f"rembg 抠图失败：{detail}") from None
            if not dst.is_file() or dst.stat().st_size == 0:
                raise CutoutError("REMBG_FAILED", "rembg 未生成输出文件")
            return dst.read_bytes()


def add_sticker_outline(
    image_bytes: bytes,
    *,
    outline_px: int = 0,
    outline_color: tuple[int, int, int] = (255, 255, 255),
    trim: bool = True,
) -> bytes:
    """Optionally trim empty transparent margins and add a crisp sticker outline around alpha."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        rgba = img.convert("RGBA")

    if trim:
        alpha = rgba.getchannel("A")
        bbox = alpha.getbbox()
        if bbox is not None:
            rgba = rgba.crop(bbox)

    if outline_px > 0:
        pad = outline_px + 2
        w, h = rgba.size
        expanded = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
        expanded.paste(rgba, (pad, pad))

        # Iterated 3x3 max filter approximates a smooth circular dilation without scipy/cv2.
        dilated = expanded.getchannel("A")
        for _ in range(outline_px):
            dilated = dilated.filter(ImageFilter.MaxFilter(3))
        # Crisp threshold + subtle anti-aliased edge for clean anime sticker borders.
        dilated = dilated.point(lambda a: 255 if a >= 128 else int(a * 2))

        border = Image.new("RGBA", expanded.size, (*outline_color, 0))
        border.putalpha(dilated)
        rgba = Image.alpha_composite(border, expanded)

    out = io.BytesIO()
    rgba.save(out, format="PNG")
    return out.getvalue()
