"""Unit tests for M3 image codecs, mock provider, and Gemini adapter."""

from __future__ import annotations

import base64
import json
import struct

import httpx
import pytest

from app.providers.image import (
    GeminiImageProvider,
    ImageError,
    ImageRequest,
    MockImageProvider,
    RefImage,
    build_image_provider,
)
from app.providers.image.gemini import estimate_gemini_image_cost
from app.providers.image.png import ext_for_content_type, make_png, parse_image_info


def _minimal_jpeg(width: int, height: int) -> bytes:
    sof0_payload = (
        struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    )
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + sof0 + b"\xff\xd9"


def _minimal_webp_vp8x(width: int, height: int) -> bytes:
    w = (width - 1).to_bytes(3, "little")
    h = (height - 1).to_bytes(3, "little")
    payload = b"\x00\x00\x00\x00" + w + h
    riff_body = b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


def test_png_jpeg_webp_parsing_and_rejection():
    png = make_png(320, 180, "rhodes-island")
    assert parse_image_info(png) == ("image/png", 320, 180)
    assert parse_image_info(_minimal_jpeg(640, 360)) == ("image/jpeg", 640, 360)
    assert parse_image_info(_minimal_webp_vp8x(512, 512)) == ("image/webp", 512, 512)
    assert ext_for_content_type("image/png") == "png"
    assert ext_for_content_type("image/jpeg") == "jpg"
    assert ext_for_content_type("image/webp") == "webp"

    with pytest.raises(ValueError):
        parse_image_info(b"")
    with pytest.raises(ValueError):
        parse_image_info(b"not an image")
    with pytest.raises(ValueError):
        ext_for_content_type("image/gif")


def test_mock_image_provider_dimensions_and_determinism():
    provider = MockImageProvider()
    req_wide = ImageRequest(prompt="雨夜废墟远景", aspect_ratio="16:9", purpose="shot_image")
    r1 = provider.generate(req_wide)
    r2 = provider.generate(req_wide)
    assert r1.data == r2.data
    assert (r1.width, r1.height, r1.content_type, r1.cost_usd) == (320, 180, "image/png", 0.0)
    assert parse_image_info(r1.data) == ("image/png", 320, 180)

    req_tall = ImageRequest(prompt="雨夜废墟远景", aspect_ratio="9:16", purpose="shot_image")
    r_tall = provider.generate(req_tall)
    assert (r_tall.width, r_tall.height) == (180, 320)

    # Adding a reference image deterministically changes output.
    ref = RefImage(name="干员甲", data=make_png(64, 64, "portrait"), content_type="image/png")
    r_with_ref = provider.generate(
        ImageRequest(
            prompt="雨夜废墟远景",
            aspect_ratio="16:9",
            purpose="shot_image",
            ref_images=[ref],
        )
    )
    assert r_with_ref.data != r1.data

    with pytest.raises(ImageError) as exc_info:
        provider.generate(ImageRequest(prompt="   ", aspect_ratio="16:9", purpose="shot_image"))
    assert exc_info.value.retryable is False


def test_gemini_provider_request_shape_ref_images_and_pricing():
    captured: dict = {}
    out_png = make_png(320, 180, "gemini-out")

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {
                                    "inlineData": {
                                        "mimeType": "image/png",
                                        "data": base64.b64encode(out_png).decode("ascii"),
                                    }
                                }
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 1290,
                },
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = GeminiImageProvider(
        api_key="test-gemini-key",
        base_url="https://example.googleapis.com",
        model="gemini-2.5-flash-image",
        client=client,
    )
    ref_bytes = make_png(64, 64, "ref-1")
    result = provider.generate(
        ImageRequest(
            prompt="舰桥雨夜全景",
            aspect_ratio="16:9",
            purpose="shot_image",
            ref_images=[RefImage(name="阿米娅", data=ref_bytes, content_type="image/png")],
        )
    )

    assert (
        captured["url"]
        == "https://example.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent"
    )
    assert captured["api_key"] == "test-gemini-key"
    gen_cfg = captured["body"]["generationConfig"]
    assert gen_cfg["responseModalities"] == ["IMAGE"]
    assert gen_cfg["imageConfig"] == {"aspectRatio": "16:9"}

    parts = captured["body"]["contents"][0]["parts"]
    assert any("阿米娅" in p.get("text", "") for p in parts)
    inline_parts = [p["inlineData"] for p in parts if "inlineData" in p]
    assert len(inline_parts) == 1
    assert inline_parts[0]["mimeType"] == "image/png"
    assert base64.b64decode(inline_parts[0]["data"]) == ref_bytes

    assert result.data == out_png
    assert (result.width, result.height, result.content_type) == (320, 180, "image/png")
    assert result.prompt_tokens == 1000
    assert result.output_tokens == 1290
    assert result.cost_usd == estimate_gemini_image_cost("gemini-2.5-flash-image", 1000, 1290)
    assert result.cost_usd == pytest.approx(0.039, abs=0.001)


@pytest.mark.parametrize(
    ("status_code", "payload", "expected_retryable"),
    [
        (429, {"error": {"message": "rate limit"}}, True),
        (503, {"error": {"message": "unavailable"}}, True),
        (401, {"error": {"message": "invalid api key"}}, False),
        (400, {"error": {"message": "bad argument"}}, False),
        (200, {"promptFeedback": {"blockReason": "SAFETY"}}, False),
        (200, {"candidates": [{"finishReason": "SAFETY", "content": {"parts": []}}]}, False),
        (
            200,
            {
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": "only text"}]}}
                ]
            },
            True,
        ),
    ],
)
def test_gemini_error_classification(status_code: int, payload: dict, expected_retryable: bool):
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(status_code, json=payload))
    )
    provider = GeminiImageProvider(api_key="test-key", client=client)
    with pytest.raises(ImageError) as exc_info:
        provider.generate(
            ImageRequest(prompt="测试镜头", aspect_ratio="16:9", purpose="shot_image")
        )
    assert exc_info.value.retryable is expected_retryable


def test_gemini_missing_key_and_factory():
    provider = GeminiImageProvider(api_key=None)
    with pytest.raises(ImageError) as exc_info:
        provider.generate(ImageRequest(prompt="测试", aspect_ratio="16:9", purpose="shot_image"))
    assert exc_info.value.retryable is False
    assert "GEMINI_API_KEY" in str(exc_info.value)

    assert isinstance(build_image_provider("mock"), MockImageProvider)
    assert isinstance(build_image_provider("gemini", gemini_api_key="k"), GeminiImageProvider)
    with pytest.raises(ValueError):
        build_image_provider("unknown-provider")
