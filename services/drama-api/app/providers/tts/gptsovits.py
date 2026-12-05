"""Local GPT-SoVITS WebAPI v2 adapter (``api_v2.py``).

Verified directly against ``D:\\GPT-SoVITS\\GPT-SoVITS-main\\api_v2.py``:
- ``POST {base_url}/tts`` with JSON payload:
  ``text``, ``text_lang``, ``ref_audio_path``, ``prompt_text``, ``prompt_lang``,
  ``aux_ref_audio_paths``, ``text_split_method``, ``speed_factor``, ``media_type="wav"``,
  ``streaming_mode=False``.
- Optional weight switching:
  ``GET {base_url}/set_gpt_weights?weights_path=...``
  ``GET {base_url}/set_sovits_weights?weights_path=...``
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.providers.tts.base import TTSError, TTSResult, Voice
from app.providers.tts.wav import make_wav

OUTPUT_SAMPLE_RATE = 24000

_URGENT_HINTS = ("急", "怒", "吼", "惊", "慌", "紧张", "激动", "燃", "喊", "生气", "panic", "angry")
_LOW_HINTS = ("悲", "泣", "冷", "沉", "疲", "叹", "低", "漠", "哀", "委屈", "sad", "calm")
_BRIGHT_HINTS = ("喜", "笑", "轻快", "雀跃", "俏", "欢", "开心", "得意", "happy", "smug")

WavNormalizer = Callable[[bytes], tuple[bytes, float]]


@dataclass(frozen=True)
class GPTSoVitsVoiceProfile:
    voice_id: str
    label: str
    ref_audio_path: str
    prompt_text: str = ""
    prompt_lang: str = "ja"
    text_lang: str = "zh"
    aux_ref_audio_paths: tuple[str, ...] = ()
    gpt_weights: str | None = None
    sovits_weights: str | None = None
    speed_factor: float = 1.0


def speed_for_emotion(base_speed: float, emotion: str | None) -> float:
    text = (emotion or "").strip().lower()
    factor = 1.0
    if text:
        if any(hint in text for hint in _URGENT_HINTS):
            factor = 1.08
        elif any(hint in text for hint in _LOW_HINTS):
            factor = 0.93
        elif any(hint in text for hint in _BRIGHT_HINTS):
            factor = 1.04
    return round(max(0.6, min(1.5, base_speed * factor)), 3)


def load_voice_profiles(
    spec: str | None, *, default_text_lang: str = "zh"
) -> tuple[GPTSoVitsVoiceProfile, ...]:
    """Load voice profiles from inline JSON or a JSON file path."""
    raw = (spec or "").strip()
    if not raw:
        return ()
    if raw.startswith(("{", "[")):
        data = json.loads(raw)
    else:
        path = Path(raw)
        if not path.is_file():
            raise ValueError(f"GPTSOVITS_VOICES_JSON 文件不存在：{path}")
        data = json.loads(path.read_text(encoding="utf-8"))

    if isinstance(data, dict):
        entries = [
            {"voice_id": voice_id, **entry}
            for voice_id, entry in data.items()
            if isinstance(entry, dict)
        ]
    elif isinstance(data, list):
        entries = [entry for entry in data if isinstance(entry, dict)]
    else:
        raise ValueError("GPTSOVITS_VOICES_JSON 必须是 JSON 对象或数组")

    profiles: list[GPTSoVitsVoiceProfile] = []
    for item in entries:
        vid = str(item.get("voice_id") or "").strip()
        ref_path = str(item.get("ref_audio_path") or "").strip()
        if not vid or not ref_path:
            raise ValueError("每个 GPT-SoVITS 音色配置必须包含 voice_id 和 ref_audio_path")
        aux = tuple(
            str(p).strip() for p in (item.get("aux_ref_audio_paths") or []) if str(p).strip()
        )
        profiles.append(
            GPTSoVitsVoiceProfile(
                voice_id=vid,
                label=str(item.get("label") or vid),
                ref_audio_path=ref_path,
                prompt_text=str(item.get("prompt_text") or ""),
                prompt_lang=str(item.get("prompt_lang") or "ja"),
                text_lang=str(item.get("text_lang") or default_text_lang),
                aux_ref_audio_paths=aux,
                gpt_weights=(str(item["gpt_weights"]).strip() or None)
                if item.get("gpt_weights")
                else None,
                sovits_weights=(str(item["sovits_weights"]).strip() or None)
                if item.get("sovits_weights")
                else None,
                speed_factor=float(item.get("speed_factor") or 1.0),
            )
        )
    return tuple(profiles)


def normalize_wav_to_24k_mono(raw_wav: bytes) -> tuple[bytes, float]:
    """Transcode GPT-SoVITS WAV output (often 32 kHz) to 16-bit mono 24 kHz PCM WAV."""
    if not raw_wav:
        raise TTSError("GPT-SoVITS 返回的音频数据为空")
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                "pipe:0",
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(OUTPUT_SAMPLE_RATE),
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "pipe:1",
            ],
            input=raw_wav,
            capture_output=True,
            check=False,
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise TTSError("未找到 ffmpeg，无法标准化 GPT-SoVITS 音频") from exc
    except subprocess.TimeoutExpired as exc:
        raise TTSError("ffmpeg 音频标准化超时") from exc

    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise TTSError(f"ffmpeg 标准化 GPT-SoVITS 音频失败：{detail}")
    pcm = proc.stdout
    if not pcm or len(pcm) % 2 != 0:
        raise TTSError("ffmpeg 输出的 PCM 数据异常")
    wav_bytes = make_wav(pcm, sample_rate=OUTPUT_SAMPLE_RATE)
    duration_sec = round((len(pcm) // 2) / OUTPUT_SAMPLE_RATE, 3)
    return wav_bytes, duration_sec


class GPTSoVitsTTSProvider:
    """TTSProvider backed by local GPT-SoVITS ``api_v2.py``."""

    name = "gptsovits"
    model = "gpt-sovits-api-v2"

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:9880",
        profiles: tuple[GPTSoVitsVoiceProfile, ...] = (),
        timeout_sec: float = 120.0,
        client: httpx.Client | None = None,
        normalizer: WavNormalizer | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._profiles = {p.voice_id: p for p in profiles}
        self._ordered = profiles
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout_sec, trust_env=False)
        self._normalizer = normalizer or normalize_wav_to_24k_mono
        self._active_gpt: str | None = None
        self._active_sovits: str | None = None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    @property
    def narrator_voice(self) -> str:
        if "narrator" in self._profiles:
            return "narrator"
        if self._ordered:
            return self._ordered[0].voice_id
        return "default"

    def list_voices(self) -> list[Voice]:
        return [Voice(p.voice_id, p.label) for p in self._ordered]

    def _ensure_weights(self, profile: GPTSoVitsVoiceProfile) -> None:
        if profile.gpt_weights and profile.gpt_weights != self._active_gpt:
            resp = self._client.get(
                f"{self._base_url}/set_gpt_weights",
                params={"weights_path": profile.gpt_weights},
            )
            if resp.status_code != 200:
                raise TTSError(f"切换 GPT 权重失败（HTTP {resp.status_code}）：{resp.text[:200]}")
            self._active_gpt = profile.gpt_weights

        if profile.sovits_weights and profile.sovits_weights != self._active_sovits:
            resp = self._client.get(
                f"{self._base_url}/set_sovits_weights",
                params={"weights_path": profile.sovits_weights},
            )
            if resp.status_code != 200:
                raise TTSError(
                    f"切换 SoVITS 权重失败（HTTP {resp.status_code}）：{resp.text[:200]}"
                )
            self._active_sovits = profile.sovits_weights

    def build_payload(
        self, text: str, profile: GPTSoVitsVoiceProfile, *, emotion: str | None = None
    ) -> dict:
        payload: dict[str, object] = {
            "text": text,
            "text_lang": profile.text_lang,
            "ref_audio_path": profile.ref_audio_path,
            "prompt_text": profile.prompt_text,
            "prompt_lang": profile.prompt_lang,
            "text_split_method": "cut5",
            "speed_factor": speed_for_emotion(profile.speed_factor, emotion),
            "media_type": "wav",
            "streaming_mode": False,
        }
        if profile.aux_ref_audio_paths:
            payload["aux_ref_audio_paths"] = list(profile.aux_ref_audio_paths)
        return payload

    def synthesize(self, text: str, voice_id: str, *, emotion: str | None = None) -> TTSResult:
        clean = text.strip()
        if not clean:
            raise TTSError("待合成文本为空")
        profile = self._profiles.get(voice_id)
        if profile is None:
            raise TTSError(
                f"未知的 GPT-SoVITS 音色：{voice_id}（请检查 GPTSOVITS_VOICES_JSON 配置）"
            )
        try:
            self._ensure_weights(profile)
            resp = self._client.post(
                f"{self._base_url}/tts",
                json=self.build_payload(clean, profile, emotion=emotion),
            )
        except httpx.HTTPError as exc:
            raise TTSError(f"调用 GPT-SoVITS API 失败：{exc}") from exc

        if resp.status_code != 200:
            raise TTSError(f"GPT-SoVITS 返回错误（HTTP {resp.status_code}）：{resp.text[:240]}")

        wav_bytes, duration_sec = self._normalizer(resp.content)
        return TTSResult(
            audio=wav_bytes,
            duration_sec=duration_sec,
            chars=len(clean),
            cost_usd=0.0,
        )


__all__ = [
    "GPTSoVitsTTSProvider",
    "GPTSoVitsVoiceProfile",
    "OUTPUT_SAMPLE_RATE",
    "load_voice_profiles",
    "normalize_wav_to_24k_mono",
    "speed_for_emotion",
]
