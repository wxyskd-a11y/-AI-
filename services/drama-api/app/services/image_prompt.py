"""Deterministic prompt & character-reference assembly for M3 image generation."""

from __future__ import annotations

from app.project_config import COMPOSITION

MAX_REF_IMAGES = 4

_FAN_CONSISTENCY_RULE = (
    "二创一致性要求：必须严格保持参考图中角色的发型发色、瞳色、种族特征（耳/角/尾等）、"
    "服装剪裁与关键配饰，不擅自更改人物设定，保持统一二次元动画插画质感。"
)
_NO_TEXT_RULE = "硬性禁止：画面中不得出现任何文字、字幕、对话气泡、水印、Logo 或乱码招牌。"
_SAFE_MARGIN_RULE = "人物主体不要贴边构图，四边预留约 15% 安全区以便后期运镜推拉摇移。"


def match_shot_characters(shot: dict, cast: list[dict]) -> list[dict]:
    """Identify which project characters appear in ``shot``, in stable appearance order.

    Longer character names are matched first in ``visual_prompt`` to avoid false hits
    when one character name is a substring of another. Speakers from ``dialogue_json``
    are always included if they belong to the project cast.
    """
    if not cast:
        return []

    by_name = {item["name"]: item for item in cast if item.get("name")}
    prompt = shot.get("visual_prompt") or ""

    # Scan visual_prompt longest-name-first and mask matched spans.
    masked = prompt
    hits: list[tuple[int, str]] = []
    for name in sorted(by_name, key=len, reverse=True):
        idx = masked.find(name)
        if idx != -1:
            hits.append((idx, name))
            masked = masked.replace(name, "\x00" * len(name))
    hits.sort(key=lambda pair: pair[0])

    ordered_names: list[str] = [name for _, name in hits]
    seen = set(ordered_names)
    for line in shot.get("dialogue_json") or []:
        speaker = (line.get("speaker") or "").strip()
        if speaker in by_name and speaker not in seen:
            ordered_names.append(speaker)
            seen.add(speaker)

    return [by_name[name] for name in ordered_names]


def build_character_ref_prompt(project: dict, character: dict) -> str:
    """Assemble the prompt for generating a single character's reference portrait."""
    sections = [
        f"角色定妆设定图：{character['name']}",
        f"角色定位：{character.get('role') or '主要角色'}",
        f"外貌锚点：{character.get('appearance_prompt') or character['name']}",
        "构图要求：单人正面半身至全身清晰设定图，纯色或中性简洁背景，光线均匀，五官与服装细节清晰可复用。",
    ]
    style_notes = (project.get("style_notes") or "").strip()
    if style_notes:
        sections.append(f"画风要求：{style_notes}")
    if project.get("content_mode") == "fan":
        sections.append(
            "二创角色设定要求：严格保留外貌锚点中的发色、瞳色、种族特征与服装配件细节，保持二次元动画设定稿一致性。"
        )
    sections.append(_NO_TEXT_RULE)
    return "\n".join(sections)


def build_shot_image_prompt(
    project: dict,
    shot: dict,
    matched_characters: list[dict],
    ref_character_names: list[str],
) -> str:
    """Assemble the final image prompt for a storyboard shot."""
    aspect_ratio = project.get("aspect_ratio") or "16:9"
    composition = COMPOSITION.get(aspect_ratio, COMPOSITION["16:9"])
    ref_set = set(ref_character_names)

    sections = [
        f"画幅与构图：{aspect_ratio}，{composition}。{_SAFE_MARGIN_RULE}",
        f"场景与景别：{shot.get('scene') or '未指定场景'} / {shot.get('shot_size') or 'medium'}",
        f"画面描述：{(shot.get('visual_prompt') or '').strip()}",
    ]

    if matched_characters:
        char_lines = []
        for char in matched_characters:
            anchor = (char.get("appearance_prompt") or "").strip()
            ref_hint = (
                "（已提供该角色参考图，请严格参照参考图外貌）" if char["name"] in ref_set else ""
            )
            if anchor:
                char_lines.append(f"- {char['name']}{ref_hint}：{anchor}")
            else:
                char_lines.append(f"- {char['name']}{ref_hint}")
        sections.append("出场角色外貌锚点：\n" + "\n".join(char_lines))

    style_notes = (project.get("style_notes") or "").strip()
    if style_notes:
        sections.append(f"画风要求：{style_notes}")

    if project.get("content_mode") == "fan":
        sections.append(_FAN_CONSISTENCY_RULE)

    sections.append(_NO_TEXT_RULE)
    return "\n".join(sections)


__all__ = [
    "MAX_REF_IMAGES",
    "build_character_ref_prompt",
    "build_shot_image_prompt",
    "match_shot_characters",
]
