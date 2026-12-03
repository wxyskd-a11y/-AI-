"""Render a pydantic model into the compact structure block prompts ask for.

Keeping the prompt's schema section generated (instead of hand-written) means a
field rename or a new enum value can never drift away from what the validator
actually accepts.
"""

from __future__ import annotations

import types
from enum import Enum
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic.fields import FieldInfo


def _constraints(info: FieldInfo) -> str:
    parts: list[str] = []
    for meta in info.metadata:
        name = type(meta).__name__
        value = getattr(meta, "min_length", None) or getattr(meta, "ge", None)
        if name == "MinLen" and value is not None:
            parts.append(f"≥{value}字")
        elif name == "MaxLen" and value is not None:
            parts.append(f"≤{value}字")
        elif name == "Ge" and value is not None:
            parts.append(f"≥{value}")
        elif name == "Le" and value is not None:
            parts.append(f"≤{value}")
    return "，".join(parts)


def _unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    origin = get_origin(annotation)
    if origin is Union or isinstance(annotation, types.UnionType):
        args = [item for item in get_args(annotation) if item is not type(None)]
        if len(args) == 1:
            return args[0], True
    return annotation, False


def describe(annotation: Any, info: FieldInfo, indent: int) -> str:
    annotation, optional = _unwrap_optional(annotation)
    origin = get_origin(annotation)
    suffix = "，可空" if optional else ""

    if isinstance(annotation, type) and issubclass(annotation, Enum):
        values = "|".join(item.value for item in annotation)
        return f"枚举({values}){suffix}"

    if origin is Literal:
        values = "|".join(str(item) for item in get_args(annotation))
        return f"取值({values}){suffix}"

    if origin in (list, tuple):
        args = get_args(annotation)
        inner = args[0] if args else str
        inner_type = get_origin(inner)
        if inner_type is Literal:
            values = "|".join(str(item) for item in get_args(inner))
            return f"数组[{values}]{suffix}"
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            body = _render_model(inner, indent + 1)
            return f"数组[对象]，每个元素结构如下（缩进一层）：\n{body}{_pad(indent)}{suffix}"
        return f"数组[{_simple(inner)}]{suffix}"

    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return f"对象，结构如下：\n{_render_model(annotation, indent + 1)}{_pad(indent)}"

    if origin is dict:
        return f"对象(键值对){suffix}"

    base = _simple(annotation)
    constraints = _constraints(info)
    tail = f"（{constraints}）" if constraints else ""
    return f"{base}{suffix}{tail}"


def _simple(annotation: Any) -> str:
    if annotation is str:
        return "字符串"
    if annotation is int:
        return "整数"
    if annotation is float:
        return "数字"
    if annotation is bool:
        return "布尔"
    return "任意值"


def _pad(indent: int) -> str:
    return "  " * indent


def _render_model(model: type[BaseModel], indent: int) -> str:
    pad = _pad(indent)
    lines: list[str] = []
    for name, info in model.model_fields.items():
        mark = "" if info.is_required() else "（可省略）"
        lines.append(f"{pad}- {name}: {describe(info.annotation, info, indent)}{mark}")
    return "\n".join(lines) + ("\n" if lines else "")


def build_schema_hint(model: type[BaseModel]) -> str:
    """Return a bullet list describing ``model`` in prompt-friendly Chinese."""
    rendered = _render_model(model, 1)
    return rendered.rstrip("\n")


__all__ = ["build_schema_hint", "describe"]
