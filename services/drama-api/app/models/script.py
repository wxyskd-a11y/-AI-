"""Pydantic models for the script and storyboard pipeline.

Every model that the LLM is asked to produce is also used to validate the
answer, so a schema violation turns into a retry instead of bad data in the
database.  Enum fields accept Chinese aliases (景别/运镜 often come back in
Chinese) and normalise them to the canonical English values.
"""

from __future__ import annotations

from enum import Enum
from itertools import pairwise
from typing import Any, Literal
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.rig import PartMotion, PartName
from app.project_config import (
    DEFAULT_DURATION_SEC,
    AspectRatio,
    ContentMode,
    OutputResolution,
    RenderStyle,
    ScriptFormat,
)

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


def _norm_or(value: Any, aliases: dict[str, str], allowed: tuple[str, ...], default: Any) -> Any:
    """Like :func:`_norm` but fall back to ``default`` instead of failing validation."""
    if value is None:
        return default
    result = _norm(value, aliases, allowed, "")
    return result if result in allowed else default


# --------------------------------------------------------------------------- #
# M7 puppet (layered sprite) vocabulary
# --------------------------------------------------------------------------- #


class Expression(str, Enum):
    neutral = "neutral"
    happy = "happy"
    smug = "smug"
    angry = "angry"
    sad = "sad"
    surprised = "surprised"
    shy = "shy"
    thinking = "thinking"
    panic = "panic"


EXPRESSIONS: tuple[str, ...] = tuple(item.value for item in Expression)

#: Substring hints, checked in order, mapping a free-form Chinese/English emotion to a sprite.
_EXPRESSION_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("panic", ("慌", "惊恐", "害怕", "恐惧", "紧张", "panic", "scared", "afraid")),
    ("surprised", ("惊", "震惊", "诧异", "疑惑", "困惑", "愣", "surprise", "shock", "confus")),
    ("smug", ("得意", "坏笑", "傲娇", "狡黠", "自信", "调皮", "smug", "proud", "tease")),
    ("angry", ("怒", "生气", "恼", "不满", "气愤", "嫌弃", "angry", "mad", "annoy")),
    ("sad", ("伤心", "难过", "委屈", "哭", "失落", "沮丧", "悲", "sad", "cry")),
    ("shy", ("害羞", "脸红", "羞", "腼腆", "shy", "blush")),
    ("thinking", ("思考", "沉思", "怀疑", "犹豫", "冷静", "think", "doubt", "calm")),
    ("happy", ("开心", "高兴", "笑", "喜", "兴奋", "愉快", "欢", "happy", "joy", "excit")),
    ("neutral", ("平静", "普通", "中性", "淡定", "无奈", "neutral", "normal")),
)


def expression_for(value: Any) -> str | None:
    """Best-effort mapping of an emotion label to one of :data:`EXPRESSIONS`."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower()
    if text in EXPRESSIONS:
        return text
    for expression, hints in _EXPRESSION_HINTS:
        if any(hint in text for hint in hints):
            return expression
    return None


LayerPosition = Literal["left", "center", "right", "fg_left", "fg_right"]
LAYER_POSITIONS: tuple[str, ...] = ("left", "center", "right", "fg_left", "fg_right")
_POSITION_ALIASES = {
    "左": "left",
    "左侧": "left",
    "中": "center",
    "中间": "center",
    "居中": "center",
    "middle": "center",
    "右": "right",
    "右侧": "right",
    "前景左": "fg_left",
    "左前景": "fg_left",
    "foreground_left": "fg_left",
    "前景右": "fg_right",
    "右前景": "fg_right",
    "foreground_right": "fg_right",
}
LayerEnter = Literal["none", "slide_left", "slide_right", "rise"]
LayerAnchor = Literal["auto", "stand", "flush"]
_ENTER_ALIASES = {
    "从左滑入": "slide_left",
    "左滑入": "slide_left",
    "从右滑入": "slide_right",
    "右滑入": "slide_right",
    "升起": "rise",
    "弹出": "rise",
    "pop": "rise",
    "无": "none",
}
ShotType = Literal["full_image", "puppet"]
Transition = Literal["cut", "fade_black", "flash"]
_TRANSITION_ALIASES = {
    "硬切": "cut",
    "切": "cut",
    "黑场": "fade_black",
    "淡入": "fade_black",
    "fade": "fade_black",
    "闪白": "flash",
    "white": "flash",
}
OverlayKind = str
BUILTIN_OVERLAY_KINDS = (
    "none",
    "halftone",
    "speed_lines",
    "spotlight",
    "grayscale",
    "vignette",
    "impact_red",
)
_OVERLAY_ALIASES = {
    "网点": "halftone",
    "半调": "halftone",
    "无": "none",
    "集中线": "speed_lines",
    "速度线": "speed_lines",
    "吐槽线": "speed_lines",
    "聚光灯": "spotlight",
    "追光": "spotlight",
    "黑白": "grayscale",
    "失色": "grayscale",
    "社死": "grayscale",
    "暗角": "vignette",
    "压迫": "vignette",
    "红闪": "impact_red",
    "警报": "impact_red",
}
_CHAR_FX_ALIASES = {
    "生气": "anger",
    "青筋": "anger",
    "暴怒": "anger",
    "冷汗": "sweat",
    "流汗": "sweat",
    "汗": "sweat",
    "震惊": "shock",
    "惊叹": "shock",
    "闪电": "shock",
    "闪光": "sparkle",
    "星星": "sparkle",
    "亮闪闪": "sparkle",
    "社死": "gloom",
    "黑线": "gloom",
    "阴沉": "gloom",
    "问号": "question",
    "疑惑": "question",
    "爱心": "heart",
    "心动": "heart",
}
PropSlot = Literal[
    "head", "eyes", "hand", "side_left", "side_right", "foreground", "center", "fullscreen"
]
PropEnter = Literal["none", "pop", "drop", "slide_left", "slide_right", "slide_up"]
StickerMotion = Literal["none", "pulse", "float", "shake", "spin"]
_PROP_SLOT_ALIASES = {
    "头顶": "head",
    "头上": "head",
    "眼睛": "eyes",
    "脸": "eyes",
    "手": "hand",
    "手持": "hand",
    "左": "side_left",
    "左侧": "side_left",
    "右": "side_right",
    "右侧": "side_right",
    "前景": "foreground",
    "居中": "center",
    "中间": "center",
    "全屏": "fullscreen",
    "满屏": "fullscreen",
    "背景框": "fullscreen",
    "边框": "fullscreen",
}
_PROP_ENTER_ALIASES = {
    "无": "none",
    "弹出": "pop",
    "掉落": "drop",
    "落下": "drop",
    "左滑": "slide_left",
    "右滑": "slide_right",
    "升起": "slide_up",
}
_STICKER_MOTION_ALIASES = {
    "无": "none",
    "静止": "none",
    "跳动": "pulse",
    "脉冲": "pulse",
    "缩放": "pulse",
    "呼吸": "pulse",
    "漂浮": "float",
    "浮动": "float",
    "颤抖": "shake",
    "抖动": "shake",
    "震动": "shake",
    "旋转": "spin",
    "转圈": "spin",
}


class PropLayer(BaseModel):
    """One unified transparent prop/FX sticker placed on a puppet shot."""

    model_config = ConfigDict(extra="ignore")

    key: str = Field(min_length=1, max_length=40)
    target: str | None = Field(default=None, max_length=20)
    slot: PropSlot = "hand"
    offset_x: float = Field(default=0.0, ge=-0.5, le=0.5)
    offset_y: float = Field(default=0.0, ge=-0.5, le=0.5)
    scale: float = Field(default=0.28, ge=0.05, le=1.5)
    rotation: float = Field(default=0.0, ge=-180.0, le=180.0)
    enter: PropEnter = "pop"
    motion: StickerMotion = "none"
    start_sec: float = Field(default=0.0, ge=0.0)
    end_sec: float | None = Field(default=None, ge=0.0)
    z_order: Literal["front", "back"] = "front"

    @field_validator("key", mode="before")
    @classmethod
    def _clean_key(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("target", mode="before")
    @classmethod
    def _clean_target(cls, value: Any) -> Any:
        if isinstance(value, str):
            text = value.strip()
            if not text or text.lower() in ("screen", "屏幕", "全局"):
                return None
            return text
        return value

    @field_validator("slot", mode="before")
    @classmethod
    def _norm_slot(cls, value: Any) -> Any:
        return _norm_or(
            value,
            _PROP_SLOT_ALIASES,
            (
                "head",
                "eyes",
                "hand",
                "side_left",
                "side_right",
                "foreground",
                "center",
                "fullscreen",
            ),
            "hand",
        )

    @field_validator("enter", mode="before")
    @classmethod
    def _norm_prop_enter(cls, value: Any) -> Any:
        return _norm_or(
            value,
            _PROP_ENTER_ALIASES,
            ("none", "pop", "drop", "slide_left", "slide_right", "slide_up"),
            "pop",
        )

    @field_validator("motion", mode="before")
    @classmethod
    def _norm_motion_loop(cls, value: Any) -> Any:
        if value in (None, ""):
            return "none"
        return _norm_or(
            value,
            _STICKER_MOTION_ALIASES,
            ("none", "pulse", "float", "shake", "spin"),
            "none",
        )

    @field_validator("z_order", mode="before")
    @classmethod
    def _norm_z(cls, value: Any) -> Any:
        return _norm_or(
            value,
            {"前": "front", "前景": "front", "后": "back", "背景": "back"},
            ("front", "back"),
            "front",
        )


LayerAction = Literal[
    "none",
    "spin",
    "wobble_spin",
    "dash",
    "run_away",
    "lie_down",
    "kneel",
    "hop",
    "nod",
    "shake_head",
]
LAYER_ACTIONS: tuple[str, ...] = (
    "none",
    "spin",
    "wobble_spin",
    "dash",
    "run_away",
    "lie_down",
    "kneel",
    "hop",
    "nod",
    "shake_head",
)
_ACTION_ALIASES = {
    "无": "none",
    "静止": "none",
    "旋转": "spin",
    "转圈": "spin",
    "原地旋转": "spin",
    "立绘旋转": "spin",
    "激动旋转": "spin",
    "摇摆": "wobble_spin",
    "左右摇摆": "wobble_spin",
    "乱跑": "dash",
    "快速乱跑": "dash",
    "快速移动": "dash",
    "狂奔": "dash",
    "来回跑": "dash",
    "逃跑": "run_away",
    "连夜逃跑": "run_away",
    "光速撤退": "run_away",
    "溜了": "run_away",
    "横放": "lie_down",
    "立绘横放": "lie_down",
    "躺平": "lie_down",
    "倒地": "lie_down",
    "趴下": "lie_down",
    "跪下横放": "lie_down",
    "滑跪横放": "lie_down",
    "跪下": "kneel",
    "下跪": "kneel",
    "滑跪": "kneel",
    "蹦跳": "hop",
    "跳跃": "hop",
    "原地蹦跳": "hop",
    "点头": "nod",
    "摇头": "shake_head",
    "疯狂摇头": "shake_head",
}


class CharacterLayer(BaseModel):
    """One character sprite placed in a puppet shot."""

    model_config = ConfigDict(extra="ignore")

    character: str = Field(min_length=1, max_length=20)
    position: LayerPosition = "center"
    view: Literal["front", "back"] = "front"
    expression: Expression = Expression.neutral
    scale: float = 1.0
    enter: LayerEnter = "none"
    flip: bool = False
    anchor: LayerAnchor = "auto"
    steady: bool = Field(default=False, strict=True)
    action: LayerAction = "none"
    fx: list[str] = Field(default_factory=list, max_length=3)
    use_rig: bool = Field(default=False, strict=True)
    part_motion: dict[PartName, PartMotion] = Field(default_factory=dict, max_length=8)

    @field_validator("action", mode="before")
    @classmethod
    def _norm_action(cls, value: Any) -> Any:
        if value in (None, ""):
            return "none"
        return _norm_or(value, _ACTION_ALIASES, LAYER_ACTIONS, "none")

    @field_validator("fx", mode="before")
    @classmethod
    def _norm_fx(cls, value: Any) -> list[str]:
        if value is None:
            return []
        raw_items = (
            [part.strip() for part in value.replace("，", ",").split(",")]
            if isinstance(value, str)
            else list(value)
            if isinstance(value, list)
            else []
        )
        cleaned: list[str] = []
        for item in raw_items:
            text = str(item).strip()
            if not text:
                continue
            mapped = _CHAR_FX_ALIASES.get(text, _CHAR_FX_ALIASES.get(text.lower(), text))
            if mapped not in cleaned:
                cleaned.append(mapped)
        return cleaned[:3]

    @model_validator(mode="after")
    def validate_part_motion(self) -> CharacterLayer:
        for part, keys in self.part_motion.items():
            if any(a.time >= b.time for a, b in pairwise(keys)):
                raise ValueError(f"部件 {part} 的关键帧时间必须严格递增")
        return self

    @field_validator("anchor", mode="before")
    @classmethod
    def _norm_anchor(cls, value: Any) -> Any:
        aliases = {"自动": "auto", "站立": "stand", "贴底": "flush", "半身": "flush"}
        return _norm_or(value, aliases, ("auto", "stand", "flush"), "auto")

    @field_validator("position", mode="before")
    @classmethod
    def _norm_position(cls, value: Any) -> Any:
        return _norm_or(value, _POSITION_ALIASES, LAYER_POSITIONS, "center")

    @field_validator("enter", mode="before")
    @classmethod
    def _norm_enter(cls, value: Any) -> Any:
        if value is None:
            return "none"
        return _norm_or(
            value, _ENTER_ALIASES, ("none", "slide_left", "slide_right", "rise"), "none"
        )

    @field_validator("view", mode="before")
    @classmethod
    def _norm_view(cls, value: Any) -> Any:
        aliases = {"正面": "front", "背面": "back", "背影": "back", "rear": "back"}
        return _norm_or(value, aliases, ("front", "back"), "front")

    @field_validator("expression", mode="before")
    @classmethod
    def _norm_expression(cls, value: Any) -> Any:
        return expression_for(value) or "neutral"

    @field_validator("scale", mode="before")
    @classmethod
    def _clamp_scale(cls, value: Any) -> Any:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 1.0
        return min(1.6, max(0.5, number))


# --------------------------------------------------------------------------- #
# HTTP request / response envelopes
# --------------------------------------------------------------------------- #


class OutlineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=40)
    genre: str = Field(min_length=1, max_length=40)
    premise: str = Field(min_length=1, max_length=600)
    episode_count: int = Field(ge=1, le=30)
    style_notes: str | None = Field(default=None, max_length=1200)
    aspect_ratio: AspectRatio = "16:9"
    target_duration_sec: int = Field(default=DEFAULT_DURATION_SEC, gt=0, strict=True)
    content_mode: ContentMode = "original"
    render_style: RenderStyle = "full_image"
    output_resolution: OutputResolution = Field(
        default_factory=lambda fields: "1080p" if fields["aspect_ratio"] == "16:9" else "720p",
        description="默认 16:9 横屏为 1080p，9:16 竖屏为 720p，可显式指定。",
    )
    script_format: ScriptFormat = "serial"


class EpisodeIdRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID


class StoryboardSplitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    episode_id: UUID
    require_approved: bool = False


class ScriptUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenes: list[Scene] = Field(min_length=1, max_length=12)
    review_notes: str | None = Field(default=None, max_length=1000)
    approve: bool = True


class ScriptApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_notes: str | None = Field(default=None, max_length=1000)


class EpisodeScriptViewResponse(BaseModel):
    episode_id: UUID
    project_id: UUID
    drama_title: str
    episode_no: int
    episode_title: str
    status: str
    script_review_status: Literal["pending", "approved"]
    script_review_notes: str | None = None
    script_approved_at: str | None = None
    characters: list[str] = Field(default_factory=list)
    scenes: list[Scene] = Field(default_factory=list)
    review_url: str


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
    action: str | None = Field(default=None, max_length=60)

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
    beats: list[Beat] = Field(min_length=1, max_length=32)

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
    scenes: list[Scene] = Field(min_length=1, max_length=12)


# --------------------------------------------------------------------------- #
# LLM payloads — storyboard
# --------------------------------------------------------------------------- #


class DialogueLine(BaseModel):
    model_config = ConfigDict(extra="ignore")

    speaker: str = Field(min_length=1, max_length=20)
    text: str = Field(min_length=1, max_length=120)
    emotion: str = Field(min_length=1, max_length=20)
    #: Sprite expression shown while this line is spoken (M7 puppet shots).
    expression: Expression | None = None

    @field_validator("expression", mode="before")
    @classmethod
    def _norm_expression(cls, value: Any) -> Any:
        return expression_for(value)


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
    # M7 puppet fields; ``None`` means "use the project render style default".
    shot_type: ShotType | None = None
    background: str | None = Field(default=None, max_length=40)
    layers: list[CharacterLayer] = Field(default_factory=list, max_length=6)
    transition_in: Transition = "cut"
    overlay: str | None = Field(default=None, max_length=40)
    sfx: list[str] = Field(default_factory=list, max_length=4)
    props: list[PropLayer] = Field(
        default_factory=list,
        max_length=8,
        validation_alias=AliasChoices("props", "stickers"),
    )

    @field_validator("sfx", mode="before")
    @classmethod
    def _norm_sfx(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            return [
                part.strip().lower() for part in value.replace("，", ",").split(",") if part.strip()
            ]
        if isinstance(value, list):
            return [str(part).strip().lower() for part in value if str(part).strip()]
        return []

    @field_validator("shot_type", mode="before")
    @classmethod
    def _norm_shot_type(cls, value: Any) -> Any:
        aliases = {"立绘": "puppet", "分层": "puppet", "layered": "puppet", "整图": "full_image"}
        if value in (None, ""):
            return None
        return _norm_or(value, aliases, ("full_image", "puppet"), None)

    @field_validator("background", mode="before")
    @classmethod
    def _norm_background(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
        return value or None

    @field_validator("transition_in", mode="before")
    @classmethod
    def _norm_transition(cls, value: Any) -> Any:
        if value in (None, ""):
            return "cut"
        return _norm_or(value, _TRANSITION_ALIASES, ("cut", "fade_black", "flash"), "cut")

    @field_validator("overlay", mode="before")
    @classmethod
    def _norm_overlay(cls, value: Any) -> Any:
        if value in (None, ""):
            return None
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            low = raw.lower().replace("-", "_").replace(" ", "_")
            if low in BUILTIN_OVERLAY_KINDS:
                return low
            if raw in _OVERLAY_ALIASES:
                return _OVERLAY_ALIASES[raw]
            if low in _OVERLAY_ALIASES:
                return _OVERLAY_ALIASES[low]
            # Allow user-defined library FX stems (safe single-segment names only).
            if "/" not in raw and "\\" not in raw and ".." not in raw:
                return raw[:40]
        return None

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
