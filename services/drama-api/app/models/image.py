"""pydantic contracts for M3 character references and shot image generation."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

AllowedImageMime = Literal["image/png", "image/jpeg", "image/webp"]
ImageTaskType = Literal["character_refs", "episode_shots"]
ImageTaskStatus = Literal["queued", "running", "completed", "partial_failed", "failed"]


class CharacterRefUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_base64: str = Field(min_length=1)
    content_type: AllowedImageMime | None = None


class CharacterRefUploadResponse(BaseModel):
    character_id: UUID
    project_id: UUID
    name: str
    ref_image_url: str
    source: Literal["uploaded"] = "uploaded"
    width: int
    height: int
    content_type: AllowedImageMime


class CharacterRefsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    character_ids: list[UUID] | None = None
    overwrite: bool = False


class CharacterRefItem(BaseModel):
    character_id: UUID
    name: str
    ref_image_url: str | None
    source: Literal["existing", "generated", "failed"]
    width: int | None = None
    height: int | None = None


class CharacterRefsResult(BaseModel):
    project_id: UUID
    characters: list[CharacterRefItem]
    failed_characters: list[str] = Field(default_factory=list)
    cost_usd: float
    warnings: list[str] = Field(default_factory=list)


class EpisodeImageGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID
    shot_nos: list[int] | None = None
    overwrite: bool = True


class ShotImageItem(BaseModel):
    shot_no: int
    image_url: str | None
    width: int | None = None
    height: int | None = None
    ref_characters: list[str] = Field(default_factory=list)
    status: str
    source: Literal["existing", "generated", "failed", "skipped_puppet"]


class EpisodeImageResult(BaseModel):
    episode_id: UUID
    shots: list[ShotImageItem]
    failed_shots: list[int] = Field(default_factory=list)
    cost_usd: float
    warnings: list[str] = Field(default_factory=list)


class ImageTaskResponse(BaseModel):
    task_id: UUID = Field(validation_alias=AliasChoices("task_id", "id"))
    task_type: ImageTaskType
    project_id: UUID
    episode_id: UUID | None = None
    status: ImageTaskStatus
    result: CharacterRefsResult | EpisodeImageResult | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime
