"""Shared text-planning settings; no media generation."""

from typing import Literal

AspectRatio = Literal["16:9", "9:16"]
ContentMode = Literal["original", "fan"]
#: ``full_image``: M3/M4 one generated picture per shot. ``puppet``: M7 layered sprites.
RenderStyle = Literal["full_image", "puppet"]
OutputResolution = Literal["720p", "1080p"]
ScriptFormat = Literal["serial", "skit"]
DEFAULT_DURATION_SEC = 180
COMPOSITION = {
    "16:9": "横构图，主体可偏三分线，左右留出平移空间，上下留少量边距",
    "9:16": "竖构图，主体居中偏上，上下留出推拉和摇镜空间",
}


def shot_count_range(target_duration_sec: int) -> tuple[int, int]:
    if target_duration_sec <= 0:
        raise ValueError("target_duration_sec 必须大于 0")
    minimum = max(1, (target_duration_sec + 5) // 6)
    return minimum, max(minimum, target_duration_sec // 4)


def scene_count_range(target_duration_sec: int) -> tuple[int, int]:
    """Scale recommended scene count with episode duration (default 180s -> 4-7 scenes)."""
    if target_duration_sec <= 0:
        raise ValueError("target_duration_sec 必须大于 0")
    if target_duration_sec <= 90:
        return 2, 4
    if target_duration_sec <= 150:
        return 3, 5
    return 4, 7


def prompt_settings(
    aspect_ratio: AspectRatio = "16:9", target_duration_sec: int = DEFAULT_DURATION_SEC
) -> dict[str, str | int]:
    minimum, maximum = shot_count_range(target_duration_sec)
    return {
        "ASPECT_RATIO": aspect_ratio,
        "TARGET_DURATION_SEC": target_duration_sec,
        "COMPOSITION": COMPOSITION[aspect_ratio],
        "SHOT_MIN": minimum,
        "SHOT_MAX": maximum,
    }
