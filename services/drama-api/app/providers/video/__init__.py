"""Factory for the offline M5 adapter."""

from app.providers.video.base import VideoProvider


def build_video_provider(name: str) -> VideoProvider:
    if name.strip().lower() == "mock":
        from app.providers.video.mock import MockVideoProvider

        return MockVideoProvider()
    raise ValueError("不支持的 VIDEO_PROVIDER，目前仅支持 mock")
