"""pydantic contracts for the M2 dubbing endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class VoiceAssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    # Optional manual choices: {"角色名": "voice_id"}; must be voices the provider offers.
    voices: dict[str, str] = Field(default_factory=dict)


class VoiceAssignment(BaseModel):
    character: str
    voice_id: str
    source: Literal["existing", "assigned", "override"]


class VoiceAssignResponse(BaseModel):
    project_id: UUID
    narrator_voice: str
    assignments: list[VoiceAssignment]
    warnings: list[str] = Field(default_factory=list)


class ShotAudio(BaseModel):
    shot_no: int
    audio_url: str | None
    duration_sec: float
    segments: int
    status: str


class VoiceSynthesizeResponse(BaseModel):
    episode_id: UUID
    shots: list[ShotAudio]
    failed_shots: list[int] = Field(default_factory=list)
    total_chars: int
    cost_usd: float
    warnings: list[str] = Field(default_factory=list)


class VoiceTaskResponse(BaseModel):
    task_id: UUID = Field(validation_alias=AliasChoices("task_id", "id"))
    episode_id: UUID
    status: Literal["queued", "running", "completed", "partial_failed", "failed"]
    result: VoiceSynthesizeResponse | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime
