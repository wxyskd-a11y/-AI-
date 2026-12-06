import pytest

from app.models.script import OutlineRequest


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ("16:9", "1080p")),
        ({"aspect_ratio": "16:9"}, ("16:9", "1080p")),
        ({"aspect_ratio": "9:16"}, ("9:16", "720p")),
        ({"output_resolution": "720p"}, ("16:9", "720p")),
        ({"aspect_ratio": "9:16", "output_resolution": "1080p"}, ("9:16", "1080p")),
    ],
)
def test_project_default_resolution_follows_aspect_ratio(options, expected):
    outline = OutlineRequest(genre="测试", premise="横屏项目格式验收", episode_count=1, **options)
    assert (outline.aspect_ratio, outline.output_resolution) == expected
