"""TTSProvider interface shared by every dubbing adapter.

Contract for M2: ``synthesize`` returns **16-bit PCM WAV** bytes.  The service
concatenates the lines of one shot with the standard library, which only works
on WAV.  An adapter whose vendor returns MP3 must transcode before returning
(FFmpeg arrives in a later milestone).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class TTSError(RuntimeError):
    """A synthesis call failed; the message must never contain credentials."""


@dataclass(frozen=True)
class TTSResult:
    audio: bytes  # WAV bytes
    duration_sec: float
    chars: int
    cost_usd: float = 0.0


@dataclass(frozen=True)
class Voice:
    voice_id: str
    label: str = ""


@runtime_checkable
class TTSProvider(Protocol):
    name: str
    model: str

    def list_voices(self) -> list[Voice]:
        """Voices a character may be assigned, in a stable order."""

    @property
    def narrator_voice(self) -> str:
        """Voice id used for narration lines."""

    def synthesize(self, text: str, voice_id: str, *, emotion: str | None = None) -> TTSResult:
        """Render one line.  Raise :class:`TTSError` on failure."""


__all__ = ["TTSError", "TTSProvider", "TTSResult", "Voice"]
