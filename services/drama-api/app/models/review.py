"""pydantic contracts for M6 automated hard-rule QC and manual approval gates."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

ReviewStage = Literal["script", "images", "final"]
ReviewAutoStatus = Literal["pass", "warn", "fail"]
ReviewDecision = Literal["pending", "approved", "rejected"]
ReviewSeverity = Literal["error", "warning"]


class ReviewIssue(BaseModel):
    severity: ReviewSeverity
    code: str
    message: str
    shot_no: int | None = None


class ReviewRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID
    stage: ReviewStage
    blocked_terms: list[str] = Field(default_factory=list)
    require_manual_approval: bool = True
    unit_image_cost_usd: float | None = Field(default=None, ge=0)


class ReviewDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]
    reviewer_note: str | None = Field(default=None, max_length=1000)
    flagged_shots: list[int] | None = None
    force: bool = False


class ReviewResponse(BaseModel):
    review_id: UUID = Field(validation_alias=AliasChoices("review_id", "id"))
    project_id: UUID
    episode_id: UUID
    stage: ReviewStage
    auto_status: ReviewAutoStatus
    decision: ReviewDecision
    issues: list[ReviewIssue] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    flagged_shots: list[int] = Field(default_factory=list)
    reviewer_note: str | None = None
    decided_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class EpisodeReviewsResponse(BaseModel):
    episode_id: UUID
    episode_status: str
    latest_by_stage: dict[str, ReviewResponse] = Field(default_factory=dict)
    reviews: list[ReviewResponse] = Field(default_factory=list)
