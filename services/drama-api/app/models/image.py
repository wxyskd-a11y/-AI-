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


class ShotImageUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    image_base64: str = Field(min_length=1)
    content_type: AllowedImageMime | None = None
    source: str = Field(default="chatgpt_plus", min_length=1, max_length=64)


class ShotImageUploadResponse(BaseModel):
    episode_id: UUID
    shot_no: int
    image_url: str
    source: str
    width: int
    height: int
    content_type: AllowedImageMime
    status: str


class CGPromptRefCharacter(BaseModel):
    name: str
    appearance_prompt: str = ""
    ref_image_url: str | None = None
    source_url: str | None = None


class CGPromptShotItem(BaseModel):
    shot_no: int
    scene: str
    shot_size: str
    importance: str
    shot_type: str
    has_image: bool
    image_url: str | None = None
    suggested_filename: str
    dialogue_summary: str = ""
    visual_prompt: str
    chatgpt_prompt: str
    ref_characters: list[CGPromptRefCharacter] = Field(default_factory=list)


class EpisodeCGPromptsResponse(BaseModel):
    episode_id: UUID
    project_id: UUID
    drama_title: str
    episode_no: int
    aspect_ratio: str
    output_resolution: str
    total_shots: int
    cg_shot_count: int
    completed_cg_count: int
    shots: list[CGPromptShotItem] = Field(default_factory=list)
