"""Pydantic models for the script and storyboard pipeline.

Every model that the LLM is asked to produce is also used to validate the
answer, so a schema violation turns into a retry instead of bad data in the
database.  Enum fields accept Chinese aliases (景别/运镜 often come back in
Chinese) and normalise them to the canonical English values.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.project_config import DEFAULT_DURATION_SEC, AspectRatio, ContentMode

# --------------------------------------------------------------------------- #
# Enumerations
# --------------------------------------------------------------------------- #


class MotionPreset(str, Enum):
    push_in = "push_in"
    pull_out = "pull_out"
    pan_left = "pan_left"
    pan_right = "pan_right"
    tilt_up = "tilt_up"
    tilt_down = "tilt_down"
    shake = "shake"
    static = "static"


MOTION_PRESETS: tuple[str, ...] = tuple(item.value for item in MotionPreset)

_MOTION_ALIASES = {
    "推进": "push_in",
    "推镜": "push_in",
    "推近": "push_in",
    "zoom_in": "push_in",
    "拉远": "pull_out",
    "拉镜": "pull_out",
    "zoom_out": "pull_out",
    "左摇": "pan_left",
    "panleft": "pan_left",
    "右摇": "pan_right",
    "panright": "pan_right",
    "上摇": "tilt_up",
    "上抬": "tilt_up",
    "下摇": "tilt_down",
    "下压": "tilt_down",
    "晃动": "shake",
    "handheld": "shake",
    "固定": "static",
    "静止": "static",
    "none": "static",
    "fixed": "static",
}


class Importance(str, Enum):
    low = "low"
    mid = "mid"
    high = "high"


_IMPORTANCE_ALIASES = {
    "medium": "mid",
    "normal": "mid",
    "中": "mid",
    "普通": "mid",
    "低": "low",
    "minor": "low",
    "高": "high",
    "critical": "high",
    "key": "high",
}


class RenderMode(str, Enum):
    still_motion = "still_motion"
    ai_video = "ai_video"


_RENDER_ALIASES = {
    "still": "still_motion",
    "static": "still_motion",
    "动态漫": "still_motion",
    "静图": "still_motion",
    "i2v": "ai_video",
    "keyframe": "ai_video",
    "video": "ai_video",
    "视频": "ai_video",
}


class ShotSize(str, Enum):
    extreme_wide = "extreme_wide"
    wide = "wide"
    full = "full"
    medium = "medium"
    medium_close = "medium_close"
    close_up = "close_up"
    extreme_close_up = "extreme_close_up"


SHOT_SIZES: tuple[str, ...] = tuple(item.value for item in ShotSize)

_SHOT_SIZE_ALIASES = {
    "大远景": "extreme_wide",
    "远景": "wide",
    "全景": "full",
    "中景": "medium",
    "中近景": "medium_close",
    "近景": "close_up",
    "特写": "close_up",
    "大特写": "extreme_close_up",
    "ecu": "extreme_close_up",
    "cu": "close_up",
    "mcu": "medium_close",
    "ms": "medium",
    "fs": "full",
    "ws": "wide",
    "ews": "extreme_wide",
}

TimeOfDay = Literal["日", "夜", "黄昏", "清晨"]

_TIME_ALIASES = {
    "day": "日",
    "night": "夜",
    "dusk": "黄昏",
    "dawn": "清晨",
    "morning": "清晨",
    "evening": "黄昏",
    "白天": "日",
    "夜晚": "夜",
    "晚上": "夜",
    "傍晚": "黄昏",
    "早晨": "清晨",
    "凌晨": "清晨",
}


def _norm(value: Any, aliases: dict[str, str], allowed: tuple[str, ...], field: str) -> Any:
    """Map a free-form enum value onto its canonical spelling."""
    if not isinstance(value, str):
        return value
    raw = value.strip()
    key = raw.lower().replace("-", "_").replace(" ", "_")
    if key in allowed:
        return key
    if key in aliases:
        return aliases[key]
    if raw in aliases:
        return aliases[raw]
    return key


# --------------------------------------------------------------------------- #
# HTTP request / response envelopes
# --------------------------------------------------------------------------- #


class OutlineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=40)
    genre: str = Field(min_length=1, max_length=40)
    premise: str = Field(min_length=1, max_length=600)
    episode_count: int = Field(ge=1, le=30)
    style_notes: str | None = Field(default=None, max_length=300)
    aspect_ratio: AspectRatio = "16:9"
    target_duration_sec: int = Field(default=DEFAULT_DURATION_SEC, gt=0, strict=True)
    content_mode: ContentMode = "original"


class EpisodeIdRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID


class UsageModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_hit_tokens: int = 0
    cache_miss_tokens: int = 0
    cost_cny: float = 0.0
    cost_usd: float = 0.0
    calls: int = 0


# --------------------------------------------------------------------------- #
# LLM payloads — outline
# --------------------------------------------------------------------------- #


class Character(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=20)
    role: str = Field(min_length=1, max_length=40)
    appearance_prompt: str = Field(min_length=10, max_length=300)
    personality: str = Field(min_length=2, max_length=200)


class EpisodePlan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    episode_no: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=40)
    summary: str = Field(min_length=20, max_length=400)
    end_hook: str = Field(min_length=4, max_length=80)


class OutlineOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    drama_title: str = Field(min_length=1, max_length=40)
    logline: str = Field(min_length=8, max_length=120)
    characters: list[Character] = Field(min_length=1, max_length=8)
    episodes: list[EpisodePlan] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def _unique_names(self) -> OutlineOut:
        names = [item.name for item in self.characters]
        if len(names) != len(set(names)):
            raise ValueError("角色名重复")
        return self


# --------------------------------------------------------------------------- #
# LLM payloads — episode script
# --------------------------------------------------------------------------- #


class Beat(BaseModel):
    """One line of the script: either spoken dialogue or a stage direction."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["dialogue", "action"] = "dialogue"
    speaker: str | None = Field(default=None, max_length=20)
    text: str = Field(min_length=1, max_length=120)
    emotion: str | None = Field(default=None, max_length=20)

    @field_validator("type", mode="before")
    @classmethod
    def _norm_type(cls, value: Any) -> Any:
        if isinstance(value, str):
            key = value.strip().lower()
            if key in {"action", "动作", "stage", "direction"}:
                return "action"
            return "dialogue"
        return value

    @model_validator(mode="after")
    def _dialogue_needs_speaker(self) -> Beat:
        if self.type == "dialogue" and not self.speaker:
            raise ValueError("对白必须给出 speaker")
        if self.type == "action":
            self.speaker = None
            self.emotion = None
        return self


class Scene(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scene_no: int = Field(ge=1)
    location: str = Field(min_length=1, max_length=40)
    time_of_day: TimeOfDay = "日"
    summary: str = Field(min_length=8, max_length=200)
    beats: list[Beat] = Field(min_length=1, max_length=24)

    @field_validator("time_of_day", mode="before")
    @classmethod
    def _norm_time(cls, value: Any) -> Any:
        if isinstance(value, str):
            key = value.strip()
            if key in {"日", "夜", "黄昏", "清晨"}:
                return key
            return _TIME_ALIASES.get(key.lower(), _TIME_ALIASES.get(key, key))
        return value


class EpisodeScript(BaseModel):
    model_config = ConfigDict(extra="ignore")

    episode_no: int = Field(ge=1)
    scenes: list[Scene] = Field(min_length=1, max_length=10)


# --------------------------------------------------------------------------- #
# LLM payloads — storyboard
# --------------------------------------------------------------------------- #


class DialogueLine(BaseModel):
    model_config = ConfigDict(extra="ignore")

    speaker: str = Field(min_length=1, max_length=20)
    text: str = Field(min_length=1, max_length=120)
    emotion: str = Field(min_length=1, max_length=20)


class Shot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shot_no: int = Field(ge=1)
    scene: str = Field(min_length=1, max_length=40)
    shot_size: ShotSize
    camera_move: str = Field(min_length=1, max_length=80)
    visual_prompt: str = Field(min_length=20, max_length=800)
    dialogue: list[DialogueLine] = Field(default_factory=list, max_length=6)
    narration: str = Field(default="", max_length=200)
    importance: Importance = Importance.mid
    render_mode: RenderMode = RenderMode.still_motion
    motion_preset: MotionPreset = MotionPreset.static
    tags: list[str] = Field(default_factory=list, max_length=8)
    upgrade_reason: str | None = None

    @field_validator("shot_size", mode="before")
    @classmethod
    def _norm_size(cls, value: Any) -> Any:
        return _norm(value, _SHOT_SIZE_ALIASES, SHOT_SIZES, "shot_size")

    @field_validator("importance", mode="before")
    @classmethod
    def _norm_importance(cls, value: Any) -> Any:
        return _norm(value, _IMPORTANCE_ALIASES, ("low", "mid", "high"), "importance")

    @field_validator("render_mode", mode="before")
    @classmethod
    def _norm_render(cls, value: Any) -> Any:
        return _norm(value, _RENDER_ALIASES, ("still_motion", "ai_video"), "render_mode")

    @field_validator("motion_preset", mode="before")
    @classmethod
    def _norm_motion(cls, value: Any) -> Any:
        return _norm(value, _MOTION_ALIASES, MOTION_PRESETS, "motion_preset")

    @field_validator("tags", mode="before")
    @classmethod
    def _norm_tags(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            return [part.strip() for part in value.replace("，", ",").split(",") if part.strip()]
        return value


class StoryboardOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    shots: list[Shot] = Field(min_length=1)


# --------------------------------------------------------------------------- #
# HTTP response models
# --------------------------------------------------------------------------- #


class EpisodeRef(BaseModel):
    episode_id: UUID
    episode_no: int
    title: str
    summary: str
    end_hook: str


class OutlineResponse(BaseModel):
    project_id: UUID
    drama_title: str
    logline: str
    characters: list[Character]
    episodes: list[EpisodeRef]
    usage: UsageModel
    attempts: int
    warnings: list[str] = Field(default_factory=list)


class EpisodeResponse(BaseModel):
    episode_id: UUID
    episode_no: int
    scenes: list[Scene]
    usage: UsageModel
    attempts: int
    warnings: list[str] = Field(default_factory=list)


class StoryboardStats(BaseModel):
    shot_count: int
    high_count: int
    high_ratio: float
    downgraded_shots: list[int] = Field(default_factory=list)
    render_modes: dict[str, int] = Field(default_factory=dict)
    motion_presets: dict[str, int] = Field(default_factory=dict)


class StoryboardResponse(BaseModel):
    episode_id: UUID
    shots: list[Shot]
    stats: StoryboardStats
    usage: UsageModel
    attempts: int
    warnings: list[str] = Field(default_factory=list)


class ShotRead(Shot):
    image_url: str | None = None
    video_url: str | None = None
    audio_url: str | None = None
    duration_sec: float | None = None
    status: str


class EpisodeShotsResponse(BaseModel):
    episode_id: UUID
    episode_no: int
    shot_count: int
    shots: list[ShotRead]
