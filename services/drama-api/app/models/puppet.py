"""Pydantic contracts for M7 puppet sprite/background assets and shot layout."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.models.image import AllowedImageMime
from app.models.script import (
    CharacterLayer,
    Expression,
    OverlayKind,
    PropLayer,
    ShotType,
    Transition,
)
from app.project_config import OutputResolution, RenderStyle, ScriptFormat

SpriteView = Literal["front", "back"]
SpriteVariant = Literal["base", "mouth_open", "eyes_closed"]
SpriteTaskStatus = Literal["queued", "running", "completed", "partial_failed", "failed"]
AllowedAudioMime = Literal["audio/wav", "audio/mpeg", "audio/ogg", "audio/mp4"]


class SpriteUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_base64: str = Field(min_length=1)
    content_type: AllowedImageMime | None = None
    view: SpriteView = "front"
    variant: SpriteVariant = "base"
    auto_cutout: bool = False
    outline_px: int = Field(default=0, ge=0, le=24)
    trim_transparent: bool = False


class SpriteItem(BaseModel):
    sprite_id: UUID
    character_id: UUID
    project_id: UUID
    character_name: str
    expression: Expression
    view: SpriteView
    variant: SpriteVariant
    url: str
    width: int
    height: int


class SpriteListResponse(BaseModel):
    character_id: UUID
    sprites: list[SpriteItem]


class BackgroundUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_base64: str = Field(min_length=1)
    content_type: AllowedImageMime | None = None


class BackgroundItem(BaseModel):
    background_id: UUID
    project_id: UUID
    key: str
    url: str
    width: int
    height: int


class BackgroundListResponse(BaseModel):
    project_id: UUID
    backgrounds: list[BackgroundItem]


class CharacterStyleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subtitle_color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")


class CharacterStyleResponse(BaseModel):
    character_id: UUID
    name: str
    subtitle_color: str


class ShotPuppetPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shot_type: ShotType | None = None
    background: str | None = Field(default=None, max_length=40)
    layers: list[CharacterLayer] | None = Field(default=None, max_length=6)
    transition_in: Transition | None = None
    overlay: OverlayKind | None = Field(default=None, max_length=40)
    sfx: list[str] | None = Field(default=None, max_length=4)
    props: list[PropLayer] | None = Field(
        default=None,
        max_length=8,
        validation_alias=AliasChoices("props", "stickers"),
    )


class PropUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_base64: str = Field(min_length=1)
    content_type: AllowedImageMime | None = None
    auto_cutout: bool = False
    outline_px: int = Field(default=0, ge=0, le=24)
    trim_transparent: bool = True


class PropItem(BaseModel):
    project_id: UUID
    key: str
    url: str
    width: int
    height: int


class PropListResponse(BaseModel):
    project_id: UUID
    props: list[PropItem]


class FxItem(BaseModel):
    project_id: UUID
    key: str
    url: str
    width: int
    height: int


class LibraryAssetsResponse(BaseModel):
    library_dir: str
    stickers_dir: str
    local_stickers: list[str] = Field(default_factory=list)
    builtin_char_fx: list[str]
    builtin_overlays: list[str]
    builtin_props: list[str]
    local_props: list[str]
    local_fx: list[str]


class StyleRefUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_base64: str = Field(min_length=1)
    content_type: AllowedImageMime | None = None


class StyleRefUploadResponse(BaseModel):
    project_id: UUID
    style_ref_url: str
    width: int
    height: int
    content_type: AllowedImageMime


class BgmUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_base64: str = Field(min_length=1)
    content_type: AllowedAudioMime | None = None
    volume: float | None = Field(default=None, ge=0.0, le=1.0)


class BgmUploadResponse(BaseModel):
    project_id: UUID
    bgm_url: str
    bgm_volume: float
    content_type: AllowedAudioMime
    bytes: int


class SfxUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audio_base64: str = Field(min_length=1)
    content_type: AllowedAudioMime | None = None


class SfxUploadResponse(BaseModel):
    project_id: UUID
    key: str
    url: str
    content_type: AllowedAudioMime
    bytes: int


class ProjectSettingsPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    render_style: RenderStyle | None = None
    output_resolution: OutputResolution | None = None
    script_format: ScriptFormat | None = None
    bgm_volume: float | None = Field(default=None, ge=0.0, le=1.0)
    style_notes: str | None = Field(default=None, max_length=1200)


class ProjectSettingsResponse(BaseModel):
    project_id: UUID
    render_style: RenderStyle
    output_resolution: OutputResolution
    script_format: ScriptFormat
    bgm_volume: float
    style_notes: str | None = None
    style_ref_url: str | None = None
    bgm_url: str | None = None


class SpriteGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expressions: list[Expression] = Field(
        default_factory=lambda: [
            Expression.neutral,
            Expression.happy,
            Expression.smug,
            Expression.angry,
            Expression.surprised,
        ],
        min_length=1,
        max_length=9,
    )
    views: list[SpriteView] = Field(default_factory=lambda: ["front"], min_length=1, max_length=2)
    variants: list[SpriteVariant] = Field(
        default_factory=lambda: ["base"], min_length=1, max_length=3
    )
    overwrite: bool = False
    auto_cutout: bool = False
    outline_px: int = Field(default=0, ge=0, le=24)


class SpriteGenItem(BaseModel):
    expression: Expression
    view: SpriteView
    variant: SpriteVariant
    url: str | None = None
    source: Literal["generated", "existing", "failed"]
    width: int | None = None
    height: int | None = None


class SpriteGenResult(BaseModel):
    project_id: UUID
    character_id: UUID
    character_name: str
    generated: int
    skipped: int
    failed: list[str]
    cost_usd: float
    items: list[SpriteGenItem]
    warnings: list[str] = Field(default_factory=list)


class SpriteTaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    task_id: UUID = Field(validation_alias=AliasChoices("task_id", "id"))
    project_id: UUID
    character_id: UUID
    status: SpriteTaskStatus
    result: SpriteGenResult | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime
