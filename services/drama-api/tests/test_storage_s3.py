"""S3Storage against a mocked transport (no network)."""

import httpx
import pytest

from app.providers.storage.base import StorageError
from app.providers.storage.s3 import S3Storage

SECRET = "super-secret-value"
KEY = "projects/p/episodes/001/audio/shot_001.wav"


def _storage(handler, endpoint="http://minio:9000"):
    return S3Storage(
        endpoint=endpoint,
        bucket="drama-assets",
        access_key="admin",
        secret_key=SECRET,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: "20260101T000000Z",
    )


def test_put_signs_request_and_returns_s3_url():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    url = _storage(handler).put(KEY, b"abc", "audio/wav")

    assert url == f"s3://drama-assets/{KEY}"
    request = seen[0]
    assert request.method == "PUT"
    assert str(request.url) == f"http://minio:9000/drama-assets/{KEY}"
    auth = request.headers["Authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=admin/20260101/us-east-1/s3/aws4_request")
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date" in auth
    assert SECRET not in auth
    assert request.content == b"abc"


def test_put_creates_missing_bucket_then_retries():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.endswith(".wav") and len(calls) == 1:
            return httpx.Response(404, content=b"<Code>NoSuchBucket</Code>")
        return httpx.Response(200)

    _storage(handler).put(KEY, b"abc", "audio/wav")

    assert calls == [
        ("PUT", f"/drama-assets/{KEY}"),
        ("PUT", "/drama-assets"),
        ("PUT", f"/drama-assets/{KEY}"),
    ]


def test_read_uses_signed_get():
    def handler(request):
        assert request.method == "GET"
        assert request.url.path == f"/drama-assets/{KEY}"
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        return httpx.Response(200, content=b"RIFF-data")

    assert _storage(handler).read(KEY) == b"RIFF-data"


def test_foreign_bucket_conflict_is_not_accepted_as_success():
    def handler(request):
        if request.url.path == "/drama-assets":
            return httpx.Response(409, content=b"<Error><Code>BucketAlreadyExists</Code></Error>")
        return httpx.Response(404, content=b"<Error><Code>NoSuchBucket</Code></Error>")

    with pytest.raises(StorageError, match="HTTP 409"):
        _storage(handler).put(KEY, b"wav", "audio/wav")


def test_put_error_does_not_leak_secret():
    storage = _storage(lambda request: httpx.Response(403, content=b"denied"))

    with pytest.raises(StorageError) as error:
        storage.put(KEY, b"abc", "audio/wav")

    assert "403" in str(error.value)
    assert SECRET not in str(error.value)


def test_unreachable_storage_raises_storage_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with pytest.raises(StorageError, match="不可达"):
        _storage(handler).put(KEY, b"abc", "audio/wav")


def test_bare_host_endpoint_defaults_to_http_and_bad_scheme_fails():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200)

    _storage(handler, endpoint="minio:9000").put(KEY, b"x", "audio/wav")
    assert seen[0].startswith("http://minio:9000/")
    with pytest.raises(ValueError):
        _storage(handler, endpoint="ftp://minio:9000")
