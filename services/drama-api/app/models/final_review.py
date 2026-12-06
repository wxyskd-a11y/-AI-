"""Contracts for an AI report and a separate decision about the reviewed render."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.render import EditAsset

ReviewStatus = Literal[
    "awaiting_edit",
    "edited",
    "queued",
    "running",
    "awaiting_human",
    "approved",
    "changes_requested",
    "failed",
]


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Literal["picture", "audio", "subtitle", "pacing", "continuity"]
    severity: Literal["warning", "blocking"]
    at_sec: float = Field(ge=0, allow_inf_nan=False)
    explanation: str = Field(min_length=1, max_length=500)


class FinalReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, max_length=1000)
    findings: list[Finding] = Field(max_length=25)


class HumanDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: Literal["approved", "changes_requested"]
    note: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def require_note_for_changes(self):
        if self.status == "changes_requested" and not self.note:
            raise ValueError("请填写返工原因")
        return self


class FinalReviewJob(BaseModel):
    render_task_id: UUID
    episode_id: UUID
    project_title: str
    episode_no: int
    status: ReviewStatus
    report: FinalReport | None = None
    reviewer_note: str | None = None
    capcut_imported_at: datetime | None = None
    edited_render_id: UUID | None = None
    source_render_task_id: UUID | None = None
    error_code: str | None = None
    created_at: datetime
    updated_at: datetime


class CapCutHandoff(BaseModel):
    render_task_id: UUID
    project_title: str
    episode_no: int
    width: int
    height: int
    fps: float
    duration_sec: float
    edit_assets: list["CapCutAsset"] = Field(default_factory=list)


class CapCutAsset(EditAsset):
    url: str = Field(exclude=True)
    index: int = Field(ge=0)
