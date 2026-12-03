"""Factory and exports for M3 image generation providers."""

from __future__ import annotations

from app.providers.image.base import ImageError, ImageProvider, ImageRequest, ImageResult, RefImage
from app.providers.image.gemini import (
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_IMAGE_MODEL,
    GeminiImageProvider,
)
from app.providers.image.mock import MockImageProvider


def build_image_provider(
    name: str,
    *,
    gemini_api_key: str | None = None,
    gemini_base_url: str = DEFAULT_GEMINI_BASE_URL,
    gemini_model: str = DEFAULT_GEMINI_IMAGE_MODEL,
) -> ImageProvider:
    normalized = name.strip().lower()
    if normalized == "mock":
        return MockImageProvider()
    if normalized == "gemini":
        return GeminiImageProvider(
            api_key=gemini_api_key,
            base_url=gemini_base_url,
            model=gemini_model,
        )
    raise ValueError(f"不支持的 IMAGE_PROVIDER：{name!r}（可选 mock / gemini）")


__all__ = [
    "GeminiImageProvider",
    "ImageError",
    "ImageProvider",
    "ImageRequest",
    "ImageResult",
    "MockImageProvider",
    "RefImage",
    "build_image_provider",
]
