"""M4 rendering API contracts."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, Field

from app.models.script import EpisodeIdRequest

EditMode = Literal["direct", "capcut"]


class RenderEpisodeRequest(EpisodeIdRequest):
    edit_mode: EditMode | None = None


class EditAsset(BaseModel):
    kind: Literal["shot", "voice", "bgm", "sfx"]
    name: str
    url: str
    start_us: int = Field(ge=0)
    duration_us: int = Field(gt=0)


class RenderResult(BaseModel):
    video_url: str
    subtitle_url: str
    width: int
    height: int
    fps: float
    duration_sec: float
    shot_count: int
    subtitle_count: int
    video_shot_count: int = 0
    fallback_shot_nos: list[int] = Field(default_factory=list)
    review_path: str | None = None
    edit_assets: list[EditAsset] = Field(default_factory=list)
    source_render_task_id: UUID | None = None


class RenderTaskResponse(BaseModel):
    task_id: UUID = Field(validation_alias=AliasChoices("task_id", "id"))
    episode_id: UUID
    status: Literal["queued", "running", "completed", "failed"]
    edit_mode: EditMode = "direct"
    result: RenderResult | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime
