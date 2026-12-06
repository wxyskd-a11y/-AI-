"""M2 dubbing: assign voices to characters, then render one audio file per shot.

Rules of this milestone (see docs/spec.md):

* one WAV per shot = narration first, then the dialogue lines in order, joined
  with a short silence; shots with no text get no audio;
* ``shots.duration_sec`` becomes spoken length + tail padding (never below a
  floor); silent shots get a fixed default so a timeline always has a length;
* audio is uploaded to object storage, the database keeps only the URL, and one
  ``assets`` row (kind ``shot_audio``) keeps per-line timings for later subtitles;
* every TTS call is logged to ``llm_calls`` (purpose ``tts``, tokens = characters);
* re-running overwrites the same object keys, so it is idempotent.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, case, delete, func, update

from app.models.tables import assets, characters, shots, utcnow
from app.models.voice import ShotAudio, VoiceAssignment
from app.providers.storage.base import ObjectStorage, StorageError
from app.providers.tts.base import TTSError, TTSProvider
from app.providers.tts.wav import concat_wav
from app.services import script_service, storyboard_service
from app.services.script_service import NotFound

GAP_SEC = 0.25
TAIL_PADDING_SEC = 0.5
MIN_SHOT_SEC = 2.0
SILENT_SHOT_SEC = 4.0
TTS_ATTEMPTS = 3  # 1 try + 2 retries, same ceiling as the LLM calls

CallLogger = Callable[[dict[str, Any]], None]


# --------------------------------------------------------------------------- #
# Voice assignment
# --------------------------------------------------------------------------- #


@dataclass
class AssignOutcome:
    project_id: UUID
    narrator_voice: str
    assignments: list[VoiceAssignment]
    warnings: list[str] = field(default_factory=list)


def assign_voices(
    engine: Engine,
    tts: TTSProvider,
    project_id: UUID,
    overrides: dict[str, str] | None = None,
) -> AssignOutcome:
    """Give every character a voice; keep existing ones unless overridden."""
    if script_service.get_project(engine, project_id) is None:
        raise NotFound(f"项目不存在：{project_id}")
    cast = script_service.get_characters(engine, project_id)
    if not cast:
        raise ValueError("项目还没有角色，请先调用 /script/outline")

    pool = [voice.voice_id for voice in tts.list_voices()]
    if not pool:
        raise ValueError("当前 TTS 适配器没有可用音色")
    overrides = overrides or {}
    names = {item["name"] for item in cast}
    unknown = sorted(set(overrides) - names)
    if unknown:
        raise ValueError("覆盖指定了不存在的角色：" + "、".join(unknown))
    bad = sorted({voice for voice in overrides.values() if voice not in pool})
    if bad:
        raise ValueError("音色不在可用列表中：" + "、".join(bad))

    warnings: list[str] = []
    assignments: list[VoiceAssignment] = []
    used = [
        item["voice_id"] for item in cast if item.get("voice_id") and item["name"] not in overrides
    ]
    stamp = utcnow()
    with engine.begin() as connection:
        cursor = 0
        for item in cast:
            name = item["name"]
            if name in overrides:
                voice, source = overrides[name], "override"
            elif item.get("voice_id"):
                assignments.append(
                    VoiceAssignment(character=name, voice_id=item["voice_id"], source="existing")
                )
                continue
            else:
                # Prefer a voice nobody uses yet; fall back to round-robin when the pool runs out.
                free = [voice for voice in pool if voice not in used]
                if free:
                    voice = free[0]
                else:
                    voice = pool[cursor % len(pool)]
                    cursor += 1
                    warnings.append(f"音色不够分，角色“{name}”与其他角色共用 {voice}")
                used.append(voice)
                source = "assigned"
            connection.execute(
                update(characters)
                .where(characters.c.id == item["id"])
                .values(voice_id=voice, updated_at=stamp)
            )
            assignments.append(VoiceAssignment(character=name, voice_id=voice, source=source))
    return AssignOutcome(project_id, tts.narrator_voice, assignments, warnings)


# --------------------------------------------------------------------------- #
# Per-episode synthesis
# --------------------------------------------------------------------------- #


@dataclass
class SynthesizeOutcome:
    episode_id: UUID
    shots: list[ShotAudio]
    failed_shots: list[int]
    total_chars: int
    cost_usd: float
    warnings: list[str] = field(default_factory=list)


def audio_key(project_id: UUID, episode_no: int, shot_no: int) -> str:
    return f"projects/{project_id}/episodes/{episode_no:03d}/audio/shot_{shot_no:03d}.wav"


def shot_segments(
    shot: dict, voices: dict[str, str], narrator: str
) -> tuple[list[dict], list[str]]:
    """Ordered lines to speak for one shot: narration, then dialogue."""
    lines: list[dict] = []
    warnings: list[str] = []
    narration = (shot.get("narration") or "").strip()
    if narration:
        lines.append({"speaker": "旁白", "voice_id": narrator, "text": narration, "emotion": None})
    for item in shot.get("dialogue_json") or []:
        text = (item.get("text") or "").strip()
        if not text:
            continue
        speaker = item.get("speaker") or ""
        voice = voices.get(speaker)
        if voice is None:
            voice = narrator
            warnings.append(f"镜头 {shot['shot_no']}：说话人“{speaker}”没有音色，改用旁白音色")
        lines.append(
            {"speaker": speaker, "voice_id": voice, "text": text, "emotion": item.get("emotion")}
        )
    return lines, warnings


def _synthesize_line(tts: TTSProvider, line: dict, log: CallLogger, episode_id: UUID):
    last_error = ""
    for attempt in range(1, TTS_ATTEMPTS + 1):
        record = {
            "provider": f"tts-{tts.name}",
            "model": tts.model,
            "purpose": "tts",
            "attempt": attempt,
            "episode_id": episode_id,
        }
        try:
            result = tts.synthesize(line["text"], line["voice_id"], emotion=line["emotion"])
        except TTSError as exc:
            last_error = str(exc)
            log({**record, "ok": False, "error": last_error[:500]})
            continue
        log(
            {
                **record,
                "ok": True,
                "prompt_tokens": result.chars,
                "completion_tokens": 0,
                "cost_estimate": result.cost_usd,
            }
        )
        return result
    raise TTSError(f"重试 {TTS_ATTEMPTS} 次仍失败：{last_error}")


def synthesize_episode(
    engine: Engine,
    tts: TTSProvider,
    storage: ObjectStorage,
    episode_id: UUID,
    call_logger: CallLogger,
    *,
    shot_nos: set[int] | None = None,
) -> SynthesizeOutcome:
    episode = script_service.get_episode(engine, episode_id)
    if episode is None:
        raise NotFound(f"剧集不存在：{episode_id}")
    rows = storyboard_service.list_shots(engine, episode_id)
    if not rows:
        raise ValueError("这一集还没有分镜，请先调用 /storyboard/split")

    if shot_nos is not None:
        if not shot_nos or not shot_nos.issubset({row["shot_no"] for row in rows}):
            raise ValueError("指定的补录镜号不存在")
        rows = [row for row in rows if row["shot_no"] in shot_nos]

    project_id = episode["project_id"]
    assign = assign_voices(engine, tts, project_id)  # fills any character still without a voice
    voices = {item.character: item.voice_id for item in assign.assignments}
    narrator = assign.narrator_voice
    finished_status = case(
        (shots.c.status.in_(("pending", "failed")), "audio_done"), else_=shots.c.status
    )

    warnings = list(assign.warnings)
    results: list[ShotAudio] = []
    failed: list[int] = []
    total_chars = 0
    total_cost = 0.0

    for shot in rows:
        shot_no = shot["shot_no"]
        key = audio_key(project_id, episode["episode_no"], shot_no)
        url = storage.url_for(key)
        lines, line_warnings = shot_segments(shot, voices, narrator)
        warnings.extend(line_warnings)
        stamp = utcnow()

        if not lines:
            with engine.begin() as connection:
                _remove_audio_assets(connection, project_id, url, shot.get("audio_url"))
                status = connection.execute(
                    update(shots)
                    .where(shots.c.id == shot["id"])
                    .values(
                        audio_url=None,
                        duration_sec=SILENT_SHOT_SEC,
                        status=finished_status,
                        updated_at=stamp,
                    )
                    .returning(shots.c.status)
                ).scalar_one()
            results.append(
                ShotAudio(
                    shot_no=shot_no,
                    audio_url=None,
                    duration_sec=SILENT_SHOT_SEC,
                    segments=0,
                    status=status,
                )
            )
            continue

        try:
            rendered = [_synthesize_line(tts, line, call_logger, episode_id) for line in lines]
            joined = concat_wav([item.audio for item in rendered], GAP_SEC)
            stored_url = storage.put(key, joined.data, "audio/wav")
        except (TTSError, StorageError) as exc:
            failed.append(shot_no)
            warnings.append(f"镜头 {shot_no} 配音失败：{exc}")
            with engine.begin() as connection:
                current = connection.execute(
                    update(shots)
                    .where(shots.c.id == shot["id"])
                    .values(
                        status=case((shots.c.status == "pending", "failed"), else_=shots.c.status),
                        retry_count=shots.c.retry_count + 1,
                        updated_at=stamp,
                    )
                    .returning(shots.c.status, shots.c.audio_url, shots.c.duration_sec)
                ).one()
            results.append(
                ShotAudio(
                    shot_no=shot_no,
                    audio_url=current.audio_url,
                    duration_sec=float(current.duration_sec or 0),
                    segments=len(lines),
                    status=current.status,
                )
            )
            continue

        chars = sum(item.chars for item in rendered)
        cost = sum(item.cost_usd for item in rendered)
        total_chars += chars
        total_cost += cost
        duration = round(max(MIN_SHOT_SEC, joined.duration_sec + TAIL_PADDING_SEC), 3)
        meta = {
            "episode_id": str(episode_id),
            "shot_no": shot_no,
            "audio_duration_sec": joined.duration_sec,
            "segments": [
                {
                    "speaker": line["speaker"],
                    "voice_id": line["voice_id"],
                    "text": line["text"],
                    "start": start,
                    "end": end,
                }
                for line, (start, end) in zip(lines, joined.timings, strict=True)
            ],
        }
        with engine.begin() as connection:
            _remove_audio_assets(connection, project_id, stored_url, shot.get("audio_url"))
            connection.execute(
                assets.insert().values(
                    id=uuid4(),
                    project_id=project_id,
                    kind="shot_audio",
                    url=stored_url,
                    meta_json=meta,
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            status = connection.execute(
                update(shots)
                .where(shots.c.id == shot["id"])
                .values(
                    audio_url=stored_url,
                    duration_sec=duration,
                    cost=func.coalesce(shots.c.cost, 0) + cost,
                    status=finished_status,
                    updated_at=stamp,
                )
                .returning(shots.c.status)
            ).scalar_one()
        results.append(
            ShotAudio(
                shot_no=shot_no,
                audio_url=stored_url,
                duration_sec=duration,
                segments=len(lines),
                status=status,
            )
        )

    return SynthesizeOutcome(
        episode_id=episode_id,
        shots=results,
        failed_shots=failed,
        total_chars=total_chars,
        cost_usd=round(total_cost, 6),
        warnings=warnings,
    )


def _remove_audio_assets(connection, project_id: UUID, url: str, previous_url: str | None) -> None:
    urls = (url, previous_url) if previous_url else (url,)
    connection.execute(
        delete(assets).where(
            assets.c.project_id == project_id,
            assets.c.kind == "shot_audio",
            assets.c.url.in_(urls),
        )
    )


__all__ = [
    "AssignOutcome",
    "SynthesizeOutcome",
    "assign_voices",
    "audio_key",
    "shot_segments",
    "synthesize_episode",
]

