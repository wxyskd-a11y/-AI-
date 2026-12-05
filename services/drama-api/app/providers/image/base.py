"""ImageProvider protocol and request/response structures for M3."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

ImagePurpose = Literal["character_ref", "shot_image", "character_sprite"]
RefRole = Literal["character", "style", "base_sprite"]


@dataclass(frozen=True)
class RefImage:
    name: str
    data: bytes
    content_type: str
    role: RefRole = "character"


@dataclass(frozen=True)
class ImageRequest:
    prompt: str
    aspect_ratio: str
    purpose: ImagePurpose
    ref_images: list[RefImage] = field(default_factory=list)


@dataclass(frozen=True)
class ImageResult:
    data: bytes
    content_type: str
    width: int
    height: int
    cost_usd: float
    prompt_tokens: int = 0
    output_tokens: int = 0
    model: str = ""


class ImageError(RuntimeError):
    """Raised when an image provider call fails."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


@runtime_checkable
class ImageProvider(Protocol):
    name: str
    model: str

    def generate(self, request: ImageRequest) -> ImageResult:
        """Render a single image for ``request``."""


__all__ = ["ImageError", "ImageProvider", "ImagePurpose", "ImageRequest", "ImageResult", "RefImage"]
