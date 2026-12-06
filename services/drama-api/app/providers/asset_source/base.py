"""Abstract interface and shared types for external character/background asset platforms."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

AssetKind = Literal["character", "background"]
ArtStage = Literal["e0", "e2", "skin"]


class AssetSourceError(Exception):
    """Error raised when querying or downloading assets from an external platform."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "ASSET_SOURCE_ERROR",
        status_code: int = 502,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable


@dataclass(frozen=True)
class AssetCandidate:
    source: str
    kind: AssetKind
    title: str
    url: str
    page_url: str | None = None
    width: int | None = None
    height: int | None = None


@dataclass(frozen=True)
class ImportedAsset:
    data: bytes
    content_type: str
    width: int
    height: int
    source: str
    source_url: str
    title: str
    page_url: str | None = None


class AssetSourceProvider(Protocol):
    name: str

    def search(self, kind: AssetKind, query: str, *, limit: int = 10) -> list[AssetCandidate]: ...

    def fetch_character_sprite(
        self,
        operator_name: str | None,
        *,
        url: str | None = None,
        stage: ArtStage = "e0",
    ) -> ImportedAsset: ...

    def fetch_background(
        self,
        query: str | None,
        *,
        url: str | None = None,
    ) -> ImportedAsset: ...

    def close(self) -> None: ...
