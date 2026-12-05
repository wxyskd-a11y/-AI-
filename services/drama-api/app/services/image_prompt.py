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

#: Default Q-version sticker art style locked from the user's flat-cel chibi reference.
DEFAULT_PUPPET_STYLE_PROMPT = (
    "2.2 头身全身站姿 Q 版二次元贴纸立绘，微侧 3/4 视角，大而蓬松的头发与兽耳、紧凑身躯配短腿"
    "厚底靴；均匀清晰的深炭黑实线描边，哑光平涂赛璐璐上色（低反光暖复古色调，头发采用利落"
    "几何块状高光，仅单层干净暗部，不用厚涂与过度渐变）；角色外轮廓紧贴一圈均匀细米白色贴纸"
    "描边；背景为纯平深靛蓝色（#1B1A40），不画复杂地景或文字，人物完整居中并四边留白，便于自动抠图。"
)

_EXPRESSION_PROMPTS: dict[str, str] = {
    "neutral": "平静自然表情，眼神专注放松，嘴角轻闭",
    "happy": "开心元气笑容，眼角微弯带高光，露出可爱小虎牙或开心微笑",
    "smug": "得意俏皮神情，微微挑眉，嘴角上扬带一点小傲娇",
    "angry": "生气鼓脸表情，眉头压低，眼神锐利微瞪",
    "sad": "委屈难过表情，八字眉、眼眶微湿，嘴角下撇",
    "surprised": "震惊呆住表情，睁大双眼、瞳孔微缩，眉毛挑起",
    "shy": "害羞脸红表情，双颊泛红斜线，眼神略微躲闪",
    "thinking": "沉思/吐槽表情，微眯眼或单手托下巴思考状",
    "panic": "慌张失措表情，睁大眼流汗滴，动作略显局促",
}
_VARIANT_PROMPTS: dict[str, str] = {
    "base": "保持标准闭嘴或自然微笑口型，双眼睁开",
    "mouth_open": "仅将嘴巴改为清晰张开说话的口型，其余姿势、发丝、服装与构图完全不变",
    "eyes_closed": "仅将双眼改为轻闭眨眼状态，其余姿势、发丝、服装与构图完全不变",
}
_VIEW_PROMPTS: dict[str, str] = {
    "front": "正面至微侧 3/4 全身站姿，面向镜头一侧",
    "back": "背面过肩视角半身至全身背影（仅见后脑勺、长发、耳朵与背影轮廓），供前景过肩镜头叠加",
}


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


def build_sprite_prompt(
    project: dict,
    character: dict,
    *,
    expression: str = "neutral",
    view: str = "front",
    variant: str = "base",
    has_char_ref: bool = False,
    has_style_ref: bool = False,
) -> str:
    """Assemble a puppet sprite prompt combining character identity + locked chibi art style."""
    style_notes = (project.get("style_notes") or "").strip() or DEFAULT_PUPPET_STYLE_PROMPT
    sections = [
        f"角色 Q 版分层立绘：{character['name']}",
        f"外貌锚点：{character.get('appearance_prompt') or character['name']}",
        f"视角与姿势：{_VIEW_PROMPTS.get(view, _VIEW_PROMPTS['front'])}",
        f"表情要求：{_EXPRESSION_PROMPTS.get(expression, _EXPRESSION_PROMPTS['neutral'])}",
        f"差分要求：{_VARIANT_PROMPTS.get(variant, _VARIANT_PROMPTS['base'])}",
        f"画风规范：{style_notes}",
    ]
    if has_char_ref:
        sections.append(
            "角色一致性：已提供角色官方立绘参考图，必须严格保留其发色、发型、耳/尾等种族特征、"
            "瞳色与核心服装剪裁（省略过于繁杂的背后重型武器以保持轮廓干净）。"
        )
    if has_style_ref:
        sections.append(
            "画风一致性：已提供画风参考图，请严格复刻参考图的头身比（约 2.2 头身全身站姿）、"
            "线稿粗细、哑光平涂赛璐璐上色、几何发丝高光与细米白贴纸描边，仅替换人物造型。"
        )
    if project.get("content_mode") == "fan":
        sections.append(_FAN_CONSISTENCY_RULE)
    sections.append(_NO_TEXT_RULE)
    return "\n".join(sections)


def build_background_prompt(project: dict, scene_description: str) -> str:
    """Assemble an empty no-character background plate prompt for M7 puppet shots."""
    aspect_ratio = project.get("aspect_ratio") or "16:9"
    style_notes = (project.get("style_notes") or "").strip()
    sections = [
        f"无人物空镜场景背景板（{aspect_ratio}）：{scene_description.strip()}",
        "构图要求：画面中绝对不要出现任何人物或角色剪影，透视干净平稳，光线与色调统一，"
        "预留前景摆放 Q 版角色立绘的空间。",
    ]
    if style_notes:
        sections.append(f"画风参考：{style_notes}")
    sections.append(_NO_TEXT_RULE)
    return "\n".join(sections)


__all__ = [
    "DEFAULT_PUPPET_STYLE_PROMPT",
    "MAX_REF_IMAGES",
    "build_background_prompt",
    "build_character_ref_prompt",
    "build_shot_image_prompt",
    "build_sprite_prompt",
    "match_shot_characters",
]
