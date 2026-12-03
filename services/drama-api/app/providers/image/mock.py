"""Deterministic offline mock image provider for tests and CI smoke runs."""

from __future__ import annotations

import hashlib

from app.providers.image.base import ImageError, ImageRequest, ImageResult
from app.providers.image.png import make_png

ASPECT_DIMENSIONS: dict[str, tuple[int, int]] = {
    "16:9": (320, 180),
    "9:16": (180, 320),
    "1:1": (256, 256),
    "3:4": (240, 320),
}


class MockImageProvider:
    name = "mock"
    model = "mock-png-v1"

    def generate(self, request: ImageRequest) -> ImageResult:
        if not request.prompt.strip():
            raise ImageError("生图提示词不能为空", retryable=False)
        dims = ASPECT_DIMENSIONS.get(request.aspect_ratio)
        if dims is None:
            raise ImageError(f"不支持的画幅：{request.aspect_ratio}", retryable=False)
        width, height = dims
        ref_sig = ",".join(
            f"{ref.name}:{hashlib.sha256(ref.data).hexdigest()[:12]}" for ref in request.ref_images
        )
        seed = f"{request.purpose}|{request.aspect_ratio}|{ref_sig}|{request.prompt}"
        data = make_png(width, height, seed)
        return ImageResult(
            data=data,
            content_type="image/png",
            width=width,
            height=height,
            cost_usd=0.0,
            prompt_tokens=len(request.prompt),
            output_tokens=0,
            model=self.model,
        )


__all__ = ["ASPECT_DIMENSIONS", "MockImageProvider"]
