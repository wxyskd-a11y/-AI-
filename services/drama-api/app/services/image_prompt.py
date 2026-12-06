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

#: Default official anime/Arknights character standing art style (normal proportions).
DEFAULT_PUPPET_STYLE_PROMPT = (
    "官方原版正常头身比二次元角色立绘，严格保持原作真实人体比例、精致清晰线稿与通透细腻的动画插画上色质感；"
    "单人半身至全身立绘，构图干净居中，不添加贴纸白边、文字或复杂背景装饰；"
    "背景为纯平深靛蓝色（#1B1A40），人物完整居中并四边留白，便于抠图并与 AVG 剧情背景自然融合。"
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
    """Assemble a puppet sprite prompt combining character identity and official art style."""
    style_notes = (project.get("style_notes") or "").strip() or DEFAULT_PUPPET_STYLE_PROMPT
    sections = [
        f"角色官方比例分层立绘：{character['name']}",
        f"外貌锚点：{character.get('appearance_prompt') or character['name']}",
        f"视角与姿势：{_VIEW_PROMPTS.get(view, _VIEW_PROMPTS['front'])}",
        f"表情要求：{_EXPRESSION_PROMPTS.get(expression, _EXPRESSION_PROMPTS['neutral'])}",
        f"差分要求：{_VARIANT_PROMPTS.get(variant, _VARIANT_PROMPTS['base'])}",
        f"画风规范：{style_notes}",
    ]
    if has_char_ref:
        sections.append(
            "角色一致性：已提供角色官方立绘参考图，必须严格保留其官方原版人体比例、五官画风、"
            "发色发型、耳/尾等种族特征、瞳色与核心服装细节（可省略过于遮挡构图的背后大型特效）。"
        )
    if has_style_ref:
        sections.append(
            "画风一致性：已提供画风参考图，请严格复刻参考图的官方立绘人体比例、"
            "线稿粗细与上色质感，仅替换人物造型。"
        )
    if project.get("content_mode") == "fan":
        sections.append(_FAN_CONSISTENCY_RULE)
    sections.append(_NO_TEXT_RULE)
    return "\n".join(sections)


def build_chatgpt_cg_prompt(
    project: dict,
    shot: dict,
    matched_characters: list[dict],
    *,
    has_ref_urls: bool = False,
) -> str:
    """Assemble a ready-to-paste ChatGPT Plus image generation prompt for a key CG shot."""
    aspect_ratio = project.get("aspect_ratio") or "16:9"
    composition = COMPOSITION.get(aspect_ratio, COMPOSITION["16:9"])
    orientation = "横屏 16:9 宽银幕" if aspect_ratio == "16:9" else f"{aspect_ratio} 画幅"
    title = project.get("title") or "二创短剧"
    sections = [
        f"请绘制一张高完成度二次元动画关键帧 CG 插画（{orientation}），"
        f"用于《{title}》名场面特写。",
        f"构图规范：{composition}。{_SAFE_MARGIN_RULE}",
        "画风与比例：严格采用精致日系商业动画/手游 CG 质感，正常官方头身比（禁止 Q 版/二头身），"
        "线条利落、光影层次丰富、表情张力强。",
        f"场景与景别：{shot.get('scene') or '未指定场景'} / {shot.get('shot_size') or 'medium'}",
        f"核心画面：{(shot.get('visual_prompt') or '').strip()}",
    ]
    if matched_characters:
        char_lines = []
        for char in matched_characters:
            anchor = (char.get("appearance_prompt") or "").strip()
            if anchor:
                char_lines.append(f"- {char['name']}：{anchor}")
            else:
                char_lines.append(f"- {char['name']}")
        ref_note = (
            "（如果同时上传了对应角色官方立绘作为附件，请严格对齐其发色、发型、瞳色、种族特征与服装细节）"
            if has_ref_urls
            else ""
        )
        sections.append(f"出场角色设定{ref_note}：\n" + "\n".join(char_lines))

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
        "预留前景摆放角色官方立绘的空间。",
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
    "build_chatgpt_cg_prompt",
    "build_shot_image_prompt",
    "build_sprite_prompt",
    "match_shot_characters",
]
