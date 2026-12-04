"""M6 lightweight hard-rule QC (script / images / final), budget gate, and manual approval."""

from __future__ import annotations

import json
import re
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, desc, func, select, update

from app.models.review import (
    EpisodeReviewsResponse,
    ReviewAutoStatus,
    ReviewDecision,
    ReviewIssue,
    ReviewResponse,
    ReviewStage,
)
from app.models.tables import assets, episodes, llm_calls, reviews, utcnow
from app.project_config import shot_count_range
from app.providers.image.gemini import DEFAULT_GEMINI_IMAGE_MODEL, GEMINI_IMAGE_PRICING
from app.providers.image.png import PNG_SIGNATURE, parse_image_info
from app.providers.storage.base import ObjectStorage, StorageError, parse_s3_url
from app.providers.video.base import has_mp4_header
from app.rules import DIALOGUE_SOFT_LIMIT, high_limit
from app.services import script_service, storyboard_service
from app.services.image_prompt import match_shot_characters
from app.services.render_media import MAX_OUTPUT_BYTES
from app.services.script_service import NotFound

MIN_IMAGE_SHORT_EDGE = 120
MIN_IMAGE_BYTES = 64
ASPECT_TOLERANCE = 0.05
MAX_EPISODE_SECONDS = 900.0

# Built-in hard-block compliance terms (explicit gore / adult / illegal solicitation).
DEFAULT_BLOCKED_TERMS: tuple[str, ...] = (
    "裸体",
    "色情",
    "淫秽",
    "强奸",
    "自杀教程",
    "制毒",
    "贩毒",
    "赌博网站",
    "血肉模糊",
    "开膛破肚",
    "碎尸",
)

_VISUAL_TEXT_RISK_PATTERNS: tuple[str, ...] = (
    "字幕",
    "水印",
    "招牌写着",
    "屏幕上显示文字",
    "对话框文字",
    "气泡文字",
)

_SRT_TIME_RE = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2}),(\d{3})\s+-->\s+(\d{2}):(\d{2}):(\d{2}),(\d{3})$"
)

_ASPECT_RATIOS = {
    "16:9": 16 / 9,
    "9:16": 9 / 16,
}


class ReviewError(ValueError):
    """Domain error with an explicit API error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _row_to_response(row: Any) -> ReviewResponse:
    issues = [ReviewIssue.model_validate(item) for item in (row["issues_json"] or [])]
    return ReviewResponse(
        review_id=row["id"],
        project_id=row["project_id"],
        episode_id=row["episode_id"],
        stage=row["stage"],
        auto_status=row["auto_status"],
        decision=row["decision"],
        issues=issues,
        metrics=dict(row["metrics_json"] or {}),
        flagged_shots=[int(n) for n in (row["flagged_shots"] or [])],
        reviewer_note=row["reviewer_note"],
        decided_at=row["decided_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _auto_status_from_issues(issues: list[ReviewIssue]) -> ReviewAutoStatus:
    if any(item.severity == "error" for item in issues):
        return "fail"
    if any(item.severity == "warning" for item in issues):
        return "warn"
    return "pass"


def _project_spent_usd(engine: Engine, project_id: UUID) -> float:
    with engine.connect() as connection:
        ep_ids = list(
            connection.execute(
                select(episodes.c.id).where(episodes.c.project_id == project_id)
            ).scalars()
        )
        if not ep_ids:
            return 0.0
        total = connection.execute(
            select(func.coalesce(func.sum(llm_calls.c.cost_estimate), 0)).where(
                llm_calls.c.episode_id.in_(ep_ids)
            )
        ).scalar_one()
    return round(float(total or 0.0), 6)


def _default_unit_image_cost(image_provider: str, gemini_image_model: str) -> float:
    if image_provider.strip().lower() == "gemini":
        price = GEMINI_IMAGE_PRICING.get(
            gemini_image_model, GEMINI_IMAGE_PRICING[DEFAULT_GEMINI_IMAGE_MODEL]
        )
        return price.fallback_per_image_usd
    return 0.0


def _review_script_stage(
    engine: Engine,
    project: dict,
    episode: dict,
    cast: list[dict],
    shot_rows: list[dict],
    *,
    blocked_terms: list[str],
    budget_limit_usd: float,
    image_provider: str,
    gemini_image_model: str,
    unit_image_cost_usd: float | None,
) -> tuple[list[ReviewIssue], dict[str, Any], list[int]]:
    if not episode.get("script_json"):
        raise ReviewError("INVALID_REQUEST", "这一集还没有剧本，请先调用 /script/episode")
    if not shot_rows:
        raise ReviewError("INVALID_REQUEST", "这一集还没有分镜，请先调用 /storyboard/split")

    issues: list[ReviewIssue] = []
    flagged: set[int] = set()
    terms = list(
        dict.fromkeys(
            [*DEFAULT_BLOCKED_TERMS, *(t.strip() for t in blocked_terms if t and t.strip())]
        )
    )
    cast_names = {item["name"] for item in cast if item.get("name")}

    # 1. Compliance term scan across episode title/summary/hook & all shots.
    header_text = " ".join(str(episode.get(k) or "") for k in ("title", "summary", "end_hook"))
    for term in terms:
        if term in header_text:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="COMPLIANCE_BLOCKED",
                    message=f"剧集大纲/简介命中敏感词「{term}」",
                )
            )

    long_dialogue_count = 0
    for shot in shot_rows:
        shot_no = int(shot["shot_no"])
        vp = str(shot.get("visual_prompt") or "")
        narration = str(shot.get("narration") or "")
        dialogues = shot.get("dialogue_json") or []

        shot_text = " ".join([vp, narration, *(str(d.get("text") or "") for d in dialogues)])
        for term in terms:
            if term in shot_text:
                flagged.add(shot_no)
                issues.append(
                    ReviewIssue(
                        severity="error",
                        code="COMPLIANCE_BLOCKED",
                        message=f"镜头 {shot_no} 命中敏感词「{term}」",
                        shot_no=shot_no,
                    )
                )

        for risk in _VISUAL_TEXT_RISK_PATTERNS:
            if risk in vp:
                issues.append(
                    ReviewIssue(
                        severity="warning",
                        code="VISUAL_PROMPT_TEXT_RISK",
                        message=f"镜头 {shot_no} 画面描述包含「{risk}」，可能诱发乱码文字",
                        shot_no=shot_no,
                    )
                )

        for line in dialogues:
            speaker = str(line.get("speaker") or "").strip()
            text = str(line.get("text") or "").strip()
            if speaker and cast_names and speaker not in cast_names:
                flagged.add(shot_no)
                issues.append(
                    ReviewIssue(
                        severity="error",
                        code="UNKNOWN_SPEAKER",
                        message=f"镜头 {shot_no} 对白说话人「{speaker}」不在项目角色名单中",
                        shot_no=shot_no,
                    )
                )
            if len(text) > DIALOGUE_SOFT_LIMIT:
                long_dialogue_count += 1
                issues.append(
                    ReviewIssue(
                        severity="warning",
                        code="DIALOGUE_TOO_LONG",
                        message=(
                            f"镜头 {shot_no} 存在超过 {DIALOGUE_SOFT_LIMIT} 字的对白"
                            f"（{len(text)} 字）"
                        ),
                        shot_no=shot_no,
                    )
                )

    # 2. Shot count & high-importance ratio checks.
    shot_min, shot_max = shot_count_range(int(project["target_duration_sec"]))
    total_shots = len(shot_rows)
    if total_shots < shot_min or total_shots > shot_max:
        issues.append(
            ReviewIssue(
                severity="error",
                code="SHOT_COUNT_OUT_OF_RANGE",
                message=f"镜头数 {total_shots} 不在目标范围 {shot_min}～{shot_max} 内",
            )
        )
    high_count = sum(1 for s in shot_rows if s.get("importance") == "high")
    max_high = high_limit(total_shots)
    if high_count > max_high:
        issues.append(
            ReviewIssue(
                severity="error",
                code="HIGH_RATIO_EXCEEDED",
                message=f"high 镜头数 {high_count} 超过上限 {max_high}（20%）",
            )
        )

    # 3. Budget gate using BUDGET_LIMIT_USD.
    spent_usd = _project_spent_usd(engine, project["id"])
    unrendered_images = sum(1 for s in shot_rows if not s.get("image_url"))
    unit_cost = (
        unit_image_cost_usd
        if unit_image_cost_usd is not None
        else _default_unit_image_cost(image_provider, gemini_image_model)
    )
    estimated_image_cost_usd = round(unrendered_images * unit_cost, 6)
    projected_total_usd = round(spent_usd + estimated_image_cost_usd, 6)

    if budget_limit_usd > 0:
        if projected_total_usd > budget_limit_usd:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="BUDGET_EXCEEDED",
                    message=(
                        f"预计项目总费用 ${projected_total_usd:.4f} 超过预算上限 "
                        f"${budget_limit_usd:.2f}"
                    ),
                )
            )
        elif projected_total_usd >= budget_limit_usd * 0.8:
            issues.append(
                ReviewIssue(
                    severity="warning",
                    code="BUDGET_NEAR_LIMIT",
                    message=(
                        f"预计项目总费用 ${projected_total_usd:.4f} 已达到预算上限 "
                        f"${budget_limit_usd:.2f} 的 80% 以上"
                    ),
                )
            )

    # 4. Fan-mode readiness hints.
    chars_with_ref = sum(1 for c in cast if c.get("ref_image_url"))
    if project.get("content_mode") == "fan" and not (project.get("style_notes") or "").strip():
        issues.append(
            ReviewIssue(
                severity="warning",
                code="FAN_STYLE_NOTES_EMPTY",
                message="二创模式（fan）尚未填写 style_notes，建议补充画风锚点以保持视觉统一",
            )
        )

    metrics = {
        "shot_count": total_shots,
        "shot_range": [shot_min, shot_max],
        "high_count": high_count,
        "max_high": max_high,
        "long_dialogue_count": long_dialogue_count,
        "spent_usd": spent_usd,
        "estimated_image_cost_usd": estimated_image_cost_usd,
        "projected_total_usd": projected_total_usd,
        "budget_limit_usd": round(float(budget_limit_usd), 6),
        "characters_total": len(cast),
        "characters_with_ref": chars_with_ref,
        "content_mode": project.get("content_mode"),
    }
    return issues, metrics, sorted(flagged)


def _is_solid_color_png(data: bytes) -> bool:
    """Detect pure-solid (e.g. all-black / all-white) 8-bit non-interlaced PNGs via stdlib."""
    if not data.startswith(PNG_SIGNATURE) or len(data) < 33:
        return False
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        chunk_type = data[pos + 4 : pos + 8]
        payload = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if chunk_type == b"IHDR" and len(payload) >= 13:
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(
                ">IIBBBBB", payload[:13]
            )
        elif chunk_type == b"IDAT":
            idat.extend(payload)
        elif chunk_type == b"IEND":
            break
    if bit_depth != 8 or interlace != 0 or width <= 0 or height <= 0:
        return False
    bpp = {0: 1, 2: 3, 6: 4}.get(color_type)
    if bpp is None:
        return False
    try:
        raw = zlib.decompress(bytes(idat))
    except zlib.error:
        return False
    stride = 1 + width * bpp
    if len(raw) < stride * height:
        return False

    # Reconstruct filter=0 scanlines (sample up to 32 rows evenly for speed).
    # Non-zero filter types fall back to False so complex natural images never false-positive.
    step = max(1, height // 32)
    first_pixel: bytes | None = None
    for y in range(0, height, step):
        row_start = y * stride
        if raw[row_start] != 0:
            return False
        pixels = raw[row_start + 1 : row_start + stride]
        if first_pixel is None:
            first_pixel = pixels[:bpp]
        if pixels != first_pixel * width:
            return False
    return first_pixel is not None


def _review_images_stage(
    storage: ObjectStorage,
    project: dict,
    cast: list[dict],
    shot_rows: list[dict],
) -> tuple[list[ReviewIssue], dict[str, Any], list[int]]:
    if not shot_rows:
        raise ReviewError("INVALID_REQUEST", "这一集还没有分镜，请先调用 /storyboard/split")

    issues: list[ReviewIssue] = []
    flagged: set[int] = set()
    target_ratio_name = project.get("aspect_ratio") or "16:9"
    target_ratio = _ASPECT_RATIOS.get(target_ratio_name, 16 / 9)
    is_fan = project.get("content_mode") == "fan"

    checked_images = 0
    missing_images = 0
    missing_ref_chars: set[str] = set()

    for shot in shot_rows:
        shot_no = int(shot["shot_no"])
        url = shot.get("image_url")
        if not url:
            missing_images += 1
            flagged.add(shot_no)
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="IMAGE_MISSING",
                    message=f"镜头 {shot_no} 尚未生成画面",
                    shot_no=shot_no,
                )
            )
            continue

        try:
            _, key = parse_s3_url(url)
            raw = storage.read(key)
        except StorageError as exc:
            flagged.add(shot_no)
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="IMAGE_UNREADABLE",
                    message=f"镜头 {shot_no} 图片无法从对象存储读取：{exc}",
                    shot_no=shot_no,
                )
            )
            continue

        checked_images += 1
        if len(raw) < MIN_IMAGE_BYTES:
            flagged.add(shot_no)
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="IMAGE_TOO_SMALL",
                    message=f"镜头 {shot_no} 图片体积异常偏小（{len(raw)} 字节）",
                    shot_no=shot_no,
                )
            )
            continue

        try:
            content_type, width, height = parse_image_info(raw)
        except ValueError as exc:
            flagged.add(shot_no)
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="IMAGE_CORRUPTED",
                    message=f"镜头 {shot_no} 图片文件头损坏：{exc}",
                    shot_no=shot_no,
                )
            )
            continue

        if min(width, height) < MIN_IMAGE_SHORT_EDGE:
            flagged.add(shot_no)
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="IMAGE_LOW_RESOLUTION",
                    message=f"镜头 {shot_no} 分辨率过低（{width}x{height}）",
                    shot_no=shot_no,
                )
            )

        actual_ratio = width / height
        if abs(actual_ratio - target_ratio) / target_ratio > ASPECT_TOLERANCE:
            flagged.add(shot_no)
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="ASPECT_RATIO_MISMATCH",
                    message=(
                        f"镜头 {shot_no} 实际尺寸 {width}x{height} 与项目画幅 "
                        f"{target_ratio_name} 不符"
                    ),
                    shot_no=shot_no,
                )
            )

        if content_type == "image/png" and _is_solid_color_png(raw):
            flagged.add(shot_no)
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="IMAGE_SOLID_COLOR",
                    message=f"镜头 {shot_no} 疑似纯色/黑屏坏图，建议重绘",
                    shot_no=shot_no,
                )
            )

        if is_fan:
            for char in match_shot_characters(shot, cast):
                if not char.get("ref_image_url"):
                    missing_ref_chars.add(char["name"])

    if missing_ref_chars:
        names = "、".join(sorted(missing_ref_chars))
        issues.append(
            ReviewIssue(
                severity="warning",
                code="MISSING_CHARACTER_REF",
                message=f"二创模式中出场角色「{names}」尚未绑定参考立绘，可能影响角色一致性",
            )
        )

    metrics = {
        "shot_count": len(shot_rows),
        "checked_images": checked_images,
        "missing_images": missing_images,
        "flagged_shot_count": len(flagged),
        "aspect_ratio": target_ratio_name,
        "missing_ref_characters": sorted(missing_ref_chars),
    }
    return issues, metrics, sorted(flagged)


def _srt_to_seconds(match: re.Match[str], offset: int) -> float:
    h, m, s, ms = (int(match.group(offset + i)) for i in range(4))
    return h * 3600 + m * 60 + s + ms / 1000.0


def _validate_srt(srt_text: str) -> tuple[int, list[ReviewIssue]]:
    issues: list[ReviewIssue] = []
    blocks = [
        block.strip() for block in re.split(r"\r?\n\s*\r?\n", srt_text.strip()) if block.strip()
    ]
    prev_end = 0.0
    cue_count = 0
    for idx, block in enumerate(blocks, start=1):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 3:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="SUBTITLE_FORMAT_INVALID",
                    message=f"SRT 第 {idx} 段格式不完整",
                )
            )
            continue
        match = _SRT_TIME_RE.match(lines[1])
        if not match:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="SUBTITLE_TIMESTAMP_INVALID",
                    message=f"SRT 第 {idx} 段时间戳格式非法",
                )
            )
            continue
        start = _srt_to_seconds(match, 1)
        end = _srt_to_seconds(match, 5)
        if end <= start:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="SUBTITLE_NON_POSITIVE_DURATION",
                    message=f"SRT 第 {idx} 段结束时间不大于开始时间",
                )
            )
        if cue_count > 0 and start < prev_end - 0.002:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="SUBTITLE_OVERLAP",
                    message=f"SRT 第 {idx} 段开始时间早于上一段结束时间，存在字幕重叠",
                )
            )
        prev_end = max(prev_end, end)
        cue_count += 1
    return cue_count, issues


def _probe_mp4_bytes(
    mp4_bytes: bytes, *, ffprobe_bin: str = "ffprobe"
) -> tuple[dict[str, Any] | None, str | None]:
    with tempfile.TemporaryDirectory(prefix="drama-review-") as tmp:
        path = Path(tmp) / "episode.mp4"
        path.write_bytes(mp4_bytes)
        cmd = [
            ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        try:
            completed = subprocess.run(cmd, capture_output=True, timeout=15.0, check=False)
        except FileNotFoundError:
            return None, "missing_ffprobe"
        except subprocess.TimeoutExpired:
            return None, "ffprobe_timeout"
        if completed.returncode != 0 or not completed.stdout:
            return None, "ffprobe_failed"
        try:
            return json.loads(completed.stdout.decode("utf-8")), None
        except ValueError:
            return None, "ffprobe_invalid_json"


def _latest_episode_asset(
    engine: Engine, project_id: UUID, episode_id: UUID, kind: str
) -> dict | None:
    with engine.connect() as connection:
        rows = (
            connection.execute(
                select(assets)
                .where(assets.c.project_id == project_id, assets.c.kind == kind)
                .order_by(desc(assets.c.created_at))
            )
            .mappings()
            .all()
        )
    ep_str = str(episode_id)
    for row in rows:
        meta = row.get("meta_json") or {}
        if isinstance(meta, dict) and meta.get("episode_id") == ep_str:
            return dict(row)
    return None


def _review_final_stage(
    engine: Engine,
    storage: ObjectStorage,
    project: dict,
    episode: dict,
    *,
    ffprobe_bin: str = "ffprobe",
) -> tuple[list[ReviewIssue], dict[str, Any], list[int]]:
    issues: list[ReviewIssue] = []
    video_asset = _latest_episode_asset(engine, project["id"], episode["id"], "episode_video")
    subtitle_asset = _latest_episode_asset(engine, project["id"], episode["id"], "episode_subtitle")

    if video_asset is None:
        issues.append(
            ReviewIssue(
                severity="error",
                code="FINAL_VIDEO_MISSING",
                message="这一集尚未生成成片 MP4，请先调用 /render/episode",
            )
        )
    if subtitle_asset is None:
        issues.append(
            ReviewIssue(
                severity="error",
                code="FINAL_SUBTITLE_MISSING",
                message="这一集缺少字幕文件 SRT，请先调用 /render/episode",
            )
        )

    video_metrics: dict[str, Any] = {}
    if video_asset is not None:
        try:
            _, key = parse_s3_url(video_asset["url"])
            mp4_bytes = storage.read(key)
        except StorageError as exc:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="FINAL_VIDEO_UNREADABLE",
                    message=f"成片 MP4 无法从对象存储读取：{exc}",
                )
            )
            mp4_bytes = b""

        if mp4_bytes:
            video_metrics["size_bytes"] = len(mp4_bytes)
            if len(mp4_bytes) > MAX_OUTPUT_BYTES:
                issues.append(
                    ReviewIssue(
                        severity="error",
                        code="FINAL_VIDEO_TOO_LARGE",
                        message=f"成片体积 {len(mp4_bytes)} 字节超过 256 MiB 上限",
                    )
                )
            if not has_mp4_header(mp4_bytes):
                issues.append(
                    ReviewIssue(
                        severity="error",
                        code="FINAL_VIDEO_INVALID_HEADER",
                        message="成片文件不是有效的 MP4 容器",
                    )
                )
            else:
                probed, probe_err = _probe_mp4_bytes(mp4_bytes, ffprobe_bin=ffprobe_bin)
                if probe_err == "missing_ffprobe":
                    issues.append(
                        ReviewIssue(
                            severity="warning",
                            code="FFPROBE_UNAVAILABLE",
                            message="当前环境未检测到 ffprobe，仅完成 MP4 文件头校验",
                        )
                    )
                elif probe_err is not None or probed is None:
                    issues.append(
                        ReviewIssue(
                            severity="error",
                            code="FINAL_VIDEO_CORRUPTED",
                            message=f"ffprobe 无法解析成片 MP4（{probe_err}）",
                        )
                    )
                else:
                    streams = probed.get("streams") or []
                    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
                    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
                    duration = float((probed.get("format") or {}).get("duration") or 0.0)
                    video_metrics["duration_sec"] = round(duration, 3)
                    if v_stream is None:
                        issues.append(
                            ReviewIssue(
                                severity="error",
                                code="FINAL_VIDEO_NO_VIDEO_STREAM",
                                message="成片缺少视频轨",
                            )
                        )
                    else:
                        w = int(v_stream.get("width") or 0)
                        h = int(v_stream.get("height") or 0)
                        video_metrics["width"] = w
                        video_metrics["height"] = h
                        video_metrics["video_codec"] = v_stream.get("codec_name")
                        target_ratio = _ASPECT_RATIOS.get(
                            project.get("aspect_ratio") or "16:9", 16 / 9
                        )
                        if (
                            w <= 0
                            or h <= 0
                            or abs((w / h) - target_ratio) / target_ratio > ASPECT_TOLERANCE
                        ):
                            issues.append(
                                ReviewIssue(
                                    severity="error",
                                    code="FINAL_ASPECT_RATIO_MISMATCH",
                                    message=(
                                        f"成片分辨率 {w}x{h} 与项目画幅 "
                                        f"{project.get('aspect_ratio')} 不一致"
                                    ),
                                )
                            )
                    if a_stream is None:
                        issues.append(
                            ReviewIssue(
                                severity="error",
                                code="FINAL_VIDEO_NO_AUDIO_STREAM",
                                message="成片缺少音频轨",
                            )
                        )
                    else:
                        video_metrics["audio_codec"] = a_stream.get("codec_name")
                    if duration <= 0 or duration > MAX_EPISODE_SECONDS:
                        issues.append(
                            ReviewIssue(
                                severity="error",
                                code="FINAL_DURATION_INVALID",
                                message=f"成片时长 {duration:.2f}s 超出允许范围",
                            )
                        )

    subtitle_cues = 0
    if subtitle_asset is not None:
        try:
            _, key = parse_s3_url(subtitle_asset["url"])
            srt_bytes = storage.read(key)
            srt_text = srt_bytes.decode("utf-8")
        except (StorageError, UnicodeDecodeError) as exc:
            issues.append(
                ReviewIssue(
                    severity="error",
                    code="FINAL_SUBTITLE_UNREADABLE",
                    message=f"字幕 SRT 读取或解码失败：{exc}",
                )
            )
        else:
            subtitle_cues, srt_issues = _validate_srt(srt_text)
            issues.extend(srt_issues)

    publish_checklist = [
        "确认片尾无黑屏、对白与字幕同步",
    ]
    if project.get("content_mode") == "fan":
        publish_checklist.extend(
            [
                "发布简介/置顶评论注明：非官方二次创作，遵守原作二创指引",
                "发布平台勾选/声明：含 AI 辅助生成内容（画面/配音）",
            ]
        )

    metrics = {
        "video_url": video_asset["url"] if video_asset else None,
        "subtitle_url": subtitle_asset["url"] if subtitle_asset else None,
        "subtitle_cues": subtitle_cues,
        "video": video_metrics,
        "content_mode": project.get("content_mode"),
        "publish_checklist": publish_checklist,
    }
    return issues, metrics, []


def run_review(
    engine: Engine,
    storage: ObjectStorage,
    episode_id: UUID,
    stage: ReviewStage,
    *,
    blocked_terms: list[str] | None = None,
    require_manual_approval: bool = True,
    budget_limit_usd: float = 10.0,
    image_provider: str = "mock",
    gemini_image_model: str = DEFAULT_GEMINI_IMAGE_MODEL,
    unit_image_cost_usd: float | None = None,
    ffprobe_bin: str = "ffprobe",
) -> ReviewResponse:
    episode = script_service.get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    project = script_service.get_project(engine, episode["project_id"])
    if project is None:
        raise NotFound(f"项目不存在：{episode['project_id']}")

    cast = script_service.get_characters(engine, project["id"])
    shot_rows = storyboard_service.list_shots(engine, episode_id)

    if stage == "script":
        issues, metrics, flagged = _review_script_stage(
            engine,
            project,
            episode,
            cast,
            shot_rows,
            blocked_terms=blocked_terms or [],
            budget_limit_usd=budget_limit_usd,
            image_provider=image_provider,
            gemini_image_model=gemini_image_model,
            unit_image_cost_usd=unit_image_cost_usd,
        )
    elif stage == "images":
        issues, metrics, flagged = _review_images_stage(storage, project, cast, shot_rows)
    else:
        issues, metrics, flagged = _review_final_stage(
            engine, storage, project, episode, ffprobe_bin=ffprobe_bin
        )

    auto_status = _auto_status_from_issues(issues)
    now = utcnow()
    decision: ReviewDecision = "pending"
    decided_at = None
    if not require_manual_approval and auto_status != "fail":
        decision = "approved"
        decided_at = now

    with engine.begin() as connection:
        row = (
            connection.execute(
                reviews.insert()
                .values(
                    id=uuid4(),
                    project_id=project["id"],
                    episode_id=episode_id,
                    stage=stage,
                    auto_status=auto_status,
                    decision=decision,
                    issues_json=[item.model_dump(mode="json") for item in issues],
                    metrics_json=metrics,
                    reviewer_note=None,
                    flagged_shots=flagged,
                    decided_at=decided_at,
                    created_at=now,
                    updated_at=now,
                )
                .returning(reviews)
            )
            .mappings()
            .one()
        )
        if stage == "final" and decision == "approved":
            connection.execute(
                update(episodes)
                .where(episodes.c.id == episode_id)
                .values(status="approved", updated_at=now)
            )
    return _row_to_response(row)


def decide_review(
    engine: Engine,
    review_id: UUID,
    *,
    decision: ReviewDecision,
    reviewer_note: str | None = None,
    flagged_shots: list[int] | None = None,
    force: bool = False,
) -> ReviewResponse:
    if decision not in ("approved", "rejected"):
        raise ReviewError("INVALID_REQUEST", "decision 只能是 approved 或 rejected")
    note = (reviewer_note or "").strip() or None

    with engine.begin() as connection:
        existing = (
            connection.execute(select(reviews).where(reviews.c.id == review_id).with_for_update())
            .mappings()
            .one_or_none()
        )
        if existing is None:
            raise NotFound(f"审查记录不存在：{review_id}")

        if decision == "approved" and existing["auto_status"] == "fail":
            if not force:
                raise ReviewError(
                    "REVIEW_FAILED_CANNOT_APPROVE",
                    "自动机审未通过（fail），请修复问题后重审，或显式传 force=true 并填写审批备注",
                )
            if not note:
                raise ReviewError(
                    "REVIEW_NOTE_REQUIRED",
                    "强制通过（force=true）必须填写 reviewer_note 留存审计说明",
                )

        merged_flagged = (
            sorted(set(flagged_shots))
            if flagged_shots is not None
            else list(existing["flagged_shots"] or [])
        )
        now = utcnow()
        updated = (
            connection.execute(
                update(reviews)
                .where(reviews.c.id == review_id)
                .values(
                    decision=decision,
                    reviewer_note=note,
                    flagged_shots=merged_flagged,
                    decided_at=now,
                    updated_at=now,
                )
                .returning(reviews)
            )
            .mappings()
            .one()
        )
        if existing["stage"] == "final":
            connection.execute(
                update(episodes)
                .where(episodes.c.id == existing["episode_id"])
                .values(status=decision, updated_at=now)
            )
    return _row_to_response(updated)


def get_review(engine: Engine, review_id: UUID) -> ReviewResponse:
    with engine.connect() as connection:
        row = (
            connection.execute(select(reviews).where(reviews.c.id == review_id))
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound(f"审查记录不存在：{review_id}")
    return _row_to_response(row)


def list_episode_reviews(
    engine: Engine, episode_id: UUID, *, stage: ReviewStage | None = None
) -> EpisodeReviewsResponse:
    episode = script_service.get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    stmt = (
        select(reviews)
        .where(reviews.c.episode_id == episode_id)
        .order_by(desc(reviews.c.created_at), desc(reviews.c.id))
    )
    if stage is not None:
        stmt = stmt.where(reviews.c.stage == stage)
    with engine.connect() as connection:
        rows = connection.execute(stmt).mappings().all()

    items = [_row_to_response(row) for row in rows]
    latest: dict[str, ReviewResponse] = {}
    for item in items:
        if item.stage not in latest:
            latest[item.stage] = item
    return EpisodeReviewsResponse(
        episode_id=episode_id,
        episode_status=episode["status"],
        latest_by_stage=latest,
        reviews=items,
    )


__all__ = [
    "DEFAULT_BLOCKED_TERMS",
    "ReviewError",
    "decide_review",
    "get_review",
    "list_episode_reviews",
    "run_review",
]
