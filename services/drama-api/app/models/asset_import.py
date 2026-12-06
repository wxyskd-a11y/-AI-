"""Pydantic contracts for importing Arknights character sprites and backgrounds from platforms."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.puppet import (
    BackgroundItem,
    SpriteItem,
    SpriteTaskResponse,
    SpriteVariant,
    SpriteView,
)
from app.models.script import Expression
from app.providers.asset_source.base import ArtStage, AssetKind

SupportedSource = Literal["prts"]


class AssetCandidateRead(BaseModel):
    source: str
    kind: AssetKind
    title: str
    url: str
    page_url: str | None = None
    width: int | None = None
    height: int | None = None


class AssetSearchResponse(BaseModel):
    source: str
    kind: AssetKind
    query: str
    items: list[AssetCandidateRead] = Field(default_factory=list)


class SpriteImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: SupportedSource = "prts"
    operator_name: str | None = Field(default=None, max_length=60)
    source_url: str | None = Field(default=None, max_length=500)
    stage: ArtStage = "e0"
    expression: Expression = Expression.neutral
    view: SpriteView = "front"
    variant: SpriteVariant = "base"
    outline_px: int = Field(default=0, ge=0, le=20)
    trim_transparent: bool = True
    subtitle_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    auto_expand_sprites: bool = True
    expand_expressions: list[Expression] | None = Field(default=None, max_length=9)
    expand_variants: list[SpriteVariant] | None = Field(default=None, max_length=3)


class SpriteImportResponse(BaseModel):
    sprite: SpriteItem
    ref_image_url: str
    source: str
    source_url: str
    source_title: str
    expansion_task: SpriteTaskResponse | None = None


class BackgroundImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source: SupportedSource = "prts"
    query: str | None = Field(default=None, max_length=120)
    source_url: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _require_query_or_url(self) -> BackgroundImportRequest:
        if not self.query and not self.source_url:
            raise ValueError("必须提供 query（背景名/文件名）或 source_url（PRTS 图片直链）")
        return self


class BackgroundImportResponse(BaseModel):
    background: BackgroundItem
    source: str
    source_url: str
    source_title: str


class BatchCharacterImportItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    character_id: UUID | None = None
    character_name: str | None = Field(default=None, max_length=60)
    operator_name: str | None = Field(default=None, max_length=60)
    source_url: str | None = Field(default=None, max_length=500)
    stage: ArtStage = "e0"
    outline_px: int = Field(default=0, ge=0, le=20)
    trim_transparent: bool = True
    subtitle_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    auto_expand_sprites: bool | None = None

    @model_validator(mode="after")
    def _require_character_target(self) -> BatchCharacterImportItem:
        if self.character_id is None and not self.character_name:
            raise ValueError("每个角色导入项必须指定 character_id 或 character_name")
        return self


class BatchBackgroundImportItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    key: str = Field(min_length=1, max_length=40)
    query: str | None = Field(default=None, max_length=120)
    source_url: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _require_query_or_url(self) -> BatchBackgroundImportItem:
        if not self.query and not self.source_url:
            raise ValueError("每个背景导入项必须提供 query 或 source_url")
        return self


class BatchProjectImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: SupportedSource = "prts"
    auto_expand_sprites: bool = True
    expand_expressions: list[Expression] | None = Field(default=None, max_length=9)
    expand_variants: list[SpriteVariant] | None = Field(default=None, max_length=3)
    characters: list[BatchCharacterImportItem] = Field(default_factory=list, max_length=20)
    backgrounds: list[BatchBackgroundImportItem] = Field(default_factory=list, max_length=20)


class BatchProjectImportResponse(BaseModel):
    project_id: UUID
    characters: list[SpriteImportResponse] = Field(default_factory=list)
    backgrounds: list[BackgroundImportResponse] = Field(default_factory=list)
    expansion_task_ids: list[UUID] = Field(default_factory=list)
