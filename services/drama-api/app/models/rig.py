"""Requests and persisted metadata for PNG character parts."""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PartName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
MAX_RIG_BYTES = 12 * 1024 * 1024


class RigPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: PartName
    parent: PartName | None = None
    pivot_x: float = Field(default=0.5, ge=0, le=1)
    pivot_y: float = Field(default=0.5, ge=0, le=1)


class RigPartUpload(RigPart):
    image_base64: str = Field(min_length=1, max_length=14_000_000)
    mouth_open_image_base64: str | None = Field(default=None, min_length=1, max_length=14_000_000)


class RigPartAsset(RigPart):
    url: str
    mouth_open_url: str | None = None


class RigUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parts: list[RigPartUpload] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_parts(self) -> "RigUpload":
        parents = {part.name: part.parent for part in self.parts}
        if len(parents) != len(self.parts):
            raise ValueError("部件名称必须唯一")
        encoded_size = sum(
            len(part.image_base64) + len(part.mouth_open_image_base64 or "") for part in self.parts
        )
        if encoded_size > MAX_RIG_BYTES * 4 // 3 + 1024:
            raise ValueError("部件 PNG 总大小不能超过 12 MiB")
        for name in parents:
            visited = {name}
            parent = parents[name]
            while parent is not None:
                if parent not in parents or parent in visited:
                    raise ValueError("父部件必须存在且不能形成循环")
                visited.add(parent)
                parent = parents[parent]
        return self


class RigRead(BaseModel):
    character_id: UUID
    view: str
    width: int
    height: int
    parts: list[RigPartAsset]


class PartKeyframe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time: float = Field(ge=0, le=900)
    x: float = Field(default=0, ge=-1, le=1)
    y: float = Field(default=0, ge=-1, le=1)
    rotation: float = Field(default=0, ge=-360, le=360)
    scale_x: float = Field(default=1, ge=0.1, le=3)
    scale_y: float = Field(default=1, ge=0.1, le=3)


PartMotion = Annotated[list[PartKeyframe], Field(min_length=1, max_length=50)]
