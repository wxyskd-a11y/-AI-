"""M2 building blocks that need no database: WAV joining, mock TTS, SigV4, keys."""

import io
import wave

import pytest

from app.providers.storage.base import StorageError, validate_key
from app.providers.storage.sigv4 import sha256_hex, sign_v4
from app.providers.tts.base import TTSError
from app.providers.tts.mock import MockTTSProvider, build_tts_provider
from app.providers.tts.wav import concat_wav, make_wav


def _wav_info(data: bytes) -> tuple[int, int, int, int]:
    with wave.open(io.BytesIO(data), "rb") as handle:
        return (
            handle.getnchannels(),
            handle.getsampwidth(),
            handle.getframerate(),
            handle.getnframes(),
        )


def test_mock_tts_is_deterministic_valid_wav():
    tts = MockTTSProvider()
    first = tts.synthesize("这双手还是我的", "mock_female_1")
    second = tts.synthesize("这双手还是我的", "mock_female_1")

    assert first.audio == second.audio
    channels, width, rate, frames = _wav_info(first.audio)
    assert (channels, width) == (1, 2)
    assert abs(frames / rate - first.duration_sec) < 0.001
    assert first.chars == 7
    assert first.cost_usd == 0.0


def test_mock_tts_duration_grows_with_text_and_has_floor():
    tts = MockTTSProvider()
    short = tts.synthesize("好", "mock_male_1")
    long = tts.synthesize("这是一句比较长的台词用来测试时长增长", "mock_male_1")

    assert short.duration_sec == 0.8
    assert long.duration_sec > short.duration_sec


@pytest.mark.parametrize(
    "text, voice", [("", "mock_male_1"), ("  ", "mock_male_1"), ("好", "nope")]
)
def test_mock_tts_rejects_bad_input(text, voice):
    with pytest.raises(TTSError):
        MockTTSProvider().synthesize(text, voice)


def test_build_tts_provider_rejects_unknown_name():
    assert build_tts_provider("mock").name == "mock"
    with pytest.raises(ValueError, match="TTS_PROVIDER"):
        build_tts_provider("other")


def test_concat_wav_inserts_gap_and_reports_timings():
    a = make_wav(b"\x01\x00" * 16000)  # 1.0 s
    b = make_wav(b"\x02\x00" * 8000)  # 0.5 s

    joined = concat_wav([a, b], gap_sec=0.25)

    assert joined.timings == [(0.0, 1.0), (1.25, 1.75)]
    assert joined.duration_sec == 1.75
    assert _wav_info(joined.data)[3] == 28000


def test_concat_wav_single_segment_has_no_gap():
    joined = concat_wav([make_wav(b"\x01\x00" * 16000)])

    assert joined.timings == [(0.0, 1.0)]
    assert joined.duration_sec == 1.0


def test_concat_wav_rejects_mismatched_or_invalid_audio():
    fast = make_wav(b"\x00\x00" * 10, sample_rate=16000)
    slow = make_wav(b"\x00\x00" * 10, sample_rate=8000)
    with pytest.raises(TTSError):
        concat_wav([fast, slow])
    with pytest.raises(TTSError):
        concat_wav([b"not a wav"])
    with pytest.raises(TTSError):
        concat_wav([])


def test_sigv4_matches_aws_documentation_example():
    """GET Object with a Range header from the AWS SigV4 documentation."""
    empty = sha256_hex(b"")
    authorization = sign_v4(
        method="GET",
        path="/test.txt",
        query=None,
        headers={
            "Host": "examplebucket.s3.amazonaws.com",
            "Range": "bytes=0-9",
            "x-amz-content-sha256": empty,
            "x-amz-date": "20130524T000000Z",
        },
        payload_sha256=empty,
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        service="s3",
        amz_date="20130524T000000Z",
    )

    assert authorization == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


@pytest.mark.parametrize("key", ["../x", "a//b", "/abs", "has space.wav", "中文.wav", "", "a/../b"])
def test_validate_key_rejects_unsafe_keys(key):
    with pytest.raises(StorageError):
        validate_key(key)


def test_validate_key_accepts_generated_keys():
    key = "projects/1b4e28ba-2fa1-11d2-883f-0016d3cca427/episodes/001/audio/shot_001.wav"
    assert validate_key(key) == key
