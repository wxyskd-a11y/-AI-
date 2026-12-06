"""Attach a BGM file downloaded from OpenTracks to a project."""

import base64
import binascii
import hashlib
import re
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid5

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update

from app.models.http import ErrorResponse
from app.models.tables import assets, episodes, projects, utcnow
from app.providers.storage.base import StorageError

router = APIRouter(tags=["BGM"])
SEARCH_URL = "https://opentracks.com/en/bgm/search"
LICENSE_URL = "https://opentracks.com/help/articles/license/"
MAX_BYTES = 24 * 1024 * 1024


class DovaCatalog(BaseModel):
    name: str = "DOVA-SYNDROME（OpenTracks）"
    search_url: str = SEARCH_URL
    license_url: str = LICENSE_URL


class DovaBgmInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_url: str = Field(max_length=300)
    title: str = Field(min_length=1, max_length=120)
    composer: str = Field(min_length=1, max_length=120)
    format: Literal["mp3", "wav"]
    data_base64: str = Field(min_length=4, max_length=MAX_BYTES * 4 // 3 + 4)
    volume: float = Field(default=0.2, ge=0, le=1)

    @field_validator("source_url")
    @classmethod
    def official_track_page(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or url.netloc not in {"opentracks.com", "cn.opentracks.com", "dova-s.jp"}
            or not re.fullmatch(r"/(?:en/)?bgm/(?:detail/\d+/?|play\d+\.html)", url.path)
        ):
            raise ValueError("请填写 OpenTracks 上的曲目详情页")
        return url._replace(query="", fragment="").geturl()


class DovaBgmResult(BaseModel):
    project_id: UUID
    bgm_url: str
    source_url: str
    volume: float


@router.get("/bgm/catalog", response_model=DovaCatalog)
def catalog() -> DovaCatalog:
    return DovaCatalog()


@router.put(
    "/episodes/{episode_id}/dova-bgm",
    response_model=DovaBgmResult,
    responses={code: {"model": ErrorResponse} for code in (400, 404, 422, 503)},
)
def attach(episode_id: UUID, payload: DovaBgmInput, request: Request) -> DovaBgmResult:
    try:
        data = base64.b64decode(payload.data_base64, validate=True)
    except binascii.Error:
        data = b""
    is_wav = data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    is_mp3 = data.startswith(b"ID3") or (len(data) > 2 and data[0] == 255 and data[1] & 224 == 224)
    if len(data) > MAX_BYTES or not (is_wav if payload.format == "wav" else is_mp3):
        raise HTTPException(
            400,
            detail={"code": "DOVA_AUDIO_INVALID", "message": "请选择不超过 24 MiB 的 MP3 或 WAV"},
        )
    storage = request.app.state.storage
    with request.app.state.engine.begin() as conn:
        project_id = conn.execute(
            select(episodes.c.project_id).where(episodes.c.id == episode_id)
        ).scalar_one_or_none()
        if project_id is None:
            raise HTTPException(404, detail={"code": "NOT_FOUND", "message": "剧集不存在"})
        conn.execute(
            select(projects.c.id).where(projects.c.id == project_id).with_for_update()
        ).scalar_one()
        digest = hashlib.sha256(data).hexdigest()
        try:
            url = storage.put(
                f"projects/{project_id}/audio/dova-{digest}.{payload.format}",
                data,
                "audio/wav" if is_wav else "audio/mpeg",
            )
        except StorageError as exc:
            raise HTTPException(
                503, detail={"code": "BGM_STORAGE_ERROR", "message": "BGM 暂时无法保存"}
            ) from exc
        stamp = utcnow()
        conn.execute(
            update(projects)
            .where(projects.c.id == project_id)
            .values(bgm_url=url, bgm_volume=payload.volume, updated_at=stamp)
        )
        details = {
            "source": "DOVA-SYNDROME",
            "source_url": payload.source_url,
            "title": payload.title,
            "composer": payload.composer,
            "license_url": LICENSE_URL,
        }
        asset_id = uuid5(project_id, f"dova:{digest}:{payload.source_url}")
        if conn.execute(select(assets.c.id).where(assets.c.id == asset_id)).scalar_one_or_none():
            conn.execute(
                update(assets)
                .where(assets.c.id == asset_id)
                .values(meta_json=details, updated_at=stamp)
            )
        else:
            conn.execute(
                assets.insert().values(
                    id=asset_id,
                    project_id=project_id,
                    kind="project_bgm",
                    url=url,
                    meta_json=details,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
    return DovaBgmResult(
        project_id=project_id, bgm_url=url, source_url=payload.source_url, volume=payload.volume
    )
