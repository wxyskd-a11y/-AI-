"""Deterministic image-to-video test adapter using local FFmpeg."""

from pathlib import Path
from tempfile import TemporaryDirectory

from app.providers.video.base import VideoError, VideoRequest, VideoResult
from app.services.render_media import (
    RenderError,
    frame_count,
    image_input,
    motion_filter,
    run_ffmpeg,
)


class MockVideoProvider:
    name = "mock"
    model = "mock-ffmpeg-motion-v1"

    def generate(self, request: VideoRequest) -> VideoResult:
        width, height = (360, 640) if request.aspect_ratio == "9:16" else (640, 360)
        frames = frame_count(request.duration_sec)
        with TemporaryDirectory(prefix="drama-video-mock-") as workdir:
            directory = Path(workdir)
            try:
                inputs = image_input(directory, request.image)
                run_ffmpeg(
                    directory,
                    "-filter_threads",
                    "1",
                    *inputs,
                    "-frames:v",
                    str(frames),
                    "-vf",
                    motion_filter("push_in", frames, width, height),
                    "-an",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "2",
                    "-preset",
                    "veryfast",
                    "-movflags",
                    "+faststart",
                    "clip.mp4",
                    timeout=45,
                )
            except RenderError as exc:
                raise VideoError(exc.code) from exc
            return VideoResult(data=(directory / "clip.mp4").read_bytes())
