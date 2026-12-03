"""M5 video submission and result contracts."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class VideoGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID
    overwrite: bool = False


class VideoShotResult(BaseModel):
    shot_no: int
    status: Literal["generated", "existing", "fallback"]
    video_url: str | None = None
    error_code: str | None = None


class VideoEpisodeResult(BaseModel):
    shots: list[VideoShotResult]
    cost_usd: float
    warnings: list[str] = Field(default_factory=list)


class VideoTaskResponse(BaseModel):
    task_id: UUID = Field(validation_alias=AliasChoices("task_id", "id"))
    episode_id: UUID
    overwrite: bool
    status: Literal["queued", "running", "completed", "partial_failed", "failed"]
    result: VideoEpisodeResult | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime
