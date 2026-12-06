"""Pluggable external asset source adapters (PRTS Wiki, etc.)."""

from app.providers.asset_source.base import (
    AssetCandidate,
    AssetSourceError,
    AssetSourceProvider,
    ImportedAsset,
)
from app.providers.asset_source.prts import PRTSAssetProvider


def build_asset_source_registry() -> dict[str, AssetSourceProvider]:
    prts = PRTSAssetProvider()
    return {prts.name: prts}


__all__ = [
    "AssetCandidate",
    "AssetSourceError",
    "AssetSourceProvider",
    "ImportedAsset",
    "PRTSAssetProvider",
    "build_asset_source_registry",
]
