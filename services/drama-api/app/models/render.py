"""M4 rendering API contracts."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, Field


class RenderResult(BaseModel):
    video_url: str
    subtitle_url: str
    width: int
    height: int
    fps: int
    duration_sec: float
    shot_count: int
    subtitle_count: int
    video_shot_count: int = 0
    fallback_shot_nos: list[int] = Field(default_factory=list)


class RenderTaskResponse(BaseModel):
    task_id: UUID = Field(validation_alias=AliasChoices("task_id", "id"))
    episode_id: UUID
    status: Literal["queued", "running", "completed", "failed"]
    result: RenderResult | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime
