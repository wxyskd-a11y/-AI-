"""Prompt template loading and rendering.

Templates live in ``app/prompts/*.md`` so the creative direction can be tuned
without touching Python.  Placeholders use ``{{NAME}}``; ``{{NAME|json}}``
serialises the value as indented JSON (used to inject the script into the
storyboard prompt).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Z0-9_]+)\s*(?:\|\s*json\s*)?\}\}")
_JSON_PLACEHOLDER = re.compile(r"\{\{\s*([A-Z0-9_]+)\s*\|\s*json\s*\}\}")


class PromptError(KeyError):
    """Raised when a template variable was not supplied."""


@lru_cache(maxsize=32)
def load(name: str) -> str:
    """Read ``app/prompts/<name>.md`` (cached)."""
    path = PROMPTS_DIR / f"{name}.md"
    if not path.exists():  # pragma: no cover - packaging guard
        raise PromptError(f"提示词模板不存在：{path}")
    return path.read_text(encoding="utf-8")


_OPTIONAL_DEFAULTS: dict[str, dict[str, str]] = {
    "storyboard_puppet": {
        "AVAILABLE_CUSTOM_FX": "无（请留空）",
        "AVAILABLE_PROPS": "墨镜、红章档案、平板、薯片、问号牌、麦克风、卡尔顿",
    }
}


def render(name: str, **variables: Any) -> str:
    """Render a template, raising :class:`PromptError` on missing variables."""
    template = load(name)
    for k, default in _OPTIONAL_DEFAULTS.get(name, {}).items():
        variables.setdefault(k, default)
    missing = sorted({m.group(1) for m in _PLACEHOLDER.finditer(template)} - set(variables))
    if missing:
        raise PromptError(f"模板 {name} 缺少变量：{', '.join(missing)}")

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        value = variables[key]
        if "|json" in match.group(0):
            # Already-serialised strings are inserted verbatim; structures are dumped.
            return (
                value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
            )
        return str(value)

    return _PLACEHOLDER.sub(replace, template)


def system_prompt() -> str:
    return load("_system")


def characters_block(characters: Iterable[Any], *, with_appearance: bool = False) -> str:
    """Render the character list for a prompt.

    ``with_appearance`` is deliberately False for script and storyboard
    prompts: appearance is injected later, during image generation, so the
    model must not spend tokens repeating (and drifting from) it.
    """
    lines: list[str] = []
    for item in characters:
        name = getattr(item, "name", "") if not isinstance(item, dict) else item.get("name", "")
        role = getattr(item, "role", None) if not isinstance(item, dict) else item.get("role")
        personality = (
            getattr(item, "personality", None)
            if not isinstance(item, dict)
            else item.get("personality")
        )
        line = f"- {name}"
        if role:
            line += f"（{role}）"
        if personality:
            line += f"：{personality}"
        lines.append(line)
        if with_appearance:
            appearance = (
                getattr(item, "appearance_prompt", "")
                if not isinstance(item, dict)
                else item.get("appearance_prompt", "")
            )
            if appearance:
                lines.append(f"  外貌：{appearance}")
    return "\n".join(lines) if lines else "（无角色）"


__all__ = ["PROMPTS_DIR", "PromptError", "characters_block", "load", "render", "system_prompt"]
