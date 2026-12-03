"""Provider-neutral image-to-video contract."""

from dataclasses import dataclass
from typing import Protocol

MAX_CLIP_BYTES = 64 * 1024 * 1024
MAX_CLIP_SECONDS = 8


@dataclass(frozen=True)
class VideoRequest:
    image: bytes
    prompt: str
    aspect_ratio: str
    duration_sec: float


@dataclass(frozen=True)
class VideoResult:
    data: bytes
    cost_usd: float = 0
    input_units: int = 0
    output_units: int = 0


class VideoError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        retryable: bool = False,
        cost_usd: float = 0,
        input_units: int = 0,
        output_units: int = 0,
    ):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.cost_usd = cost_usd
        self.input_units = input_units
        self.output_units = output_units


class VideoProvider(Protocol):
    name: str
    model: str

    def generate(self, request: VideoRequest) -> VideoResult:
        """Return MP4 bytes; failures must include available usage and retryability."""
        ...


def has_mp4_header(data: bytes) -> bool:
    return 12 <= len(data) <= MAX_CLIP_BYTES and data[4:8] == b"ftyp"
