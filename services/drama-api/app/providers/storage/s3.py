"""S3-compatible storage (MinIO) over httpx with SigV4 signing.

Path-style addressing (``endpoint/bucket/key``), which MinIO uses by default.
The bucket is created on first use if MinIO answers NoSuchBucket, because the
M0 compose file deliberately does not create it.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from app.providers.storage.base import StorageError, validate_key
from app.providers.storage.sigv4 import sha256_hex, sign_v4

REGION = "us-east-1"  # MinIO's default; it does not enforce regions otherwise.


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


class S3Storage:
    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        client: httpx.Client | None = None,
        clock: Callable[[], str] = _utc_stamp,
    ) -> None:
        if "://" not in endpoint:
            endpoint = f"http://{endpoint}"  # tolerate a bare host:port
        parts = urlsplit(endpoint)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("MINIO_ENDPOINT 必须形如 http://host:port")
        self._base = f"{parts.scheme}://{parts.netloc}"
        self._host = parts.netloc
        self.bucket = bucket
        self._access_key = access_key
        self._secret_key = secret_key
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=30.0, trust_env=False)
        self._clock = clock

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _request(
        self, method: str, path: str, data: bytes, content_type: str | None
    ) -> tuple[int, bytes]:
        payload_hash = sha256_hex(data)
        stamp = self._clock()
        signed = {
            "host": self._host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": stamp,
        }
        authorization = sign_v4(
            method=method,
            path=path,
            query=None,
            headers=signed,
            payload_sha256=payload_hash,
            access_key=self._access_key,
            secret_key=self._secret_key,
            region=REGION,
            service="s3",
            amz_date=stamp,
        )
        headers = {
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": stamp,
            "Authorization": authorization,
        }
        if content_type:
            headers["Content-Type"] = content_type
        try:
            response = self._client.request(
                method, f"{self._base}{path}", content=data, headers=headers
            )
        except httpx.HTTPError as exc:
            raise StorageError(f"对象存储不可达（{type(exc).__name__}）") from None
        return response.status_code, response.content

    def ensure_bucket(self) -> None:
        status, body = self._request("PUT", f"/{self.bucket}", b"", None)
        if status == 200 or (status == 409 and _error_code(body) == "BucketAlreadyOwnedByYou"):
            return
        raise StorageError(f"创建存储桶失败（HTTP {status}）")

    def url_for(self, key: str) -> str:
        return f"s3://{self.bucket}/{validate_key(key)}"

    def read(self, key: str) -> bytes:
        path = f"/{self.bucket}/{validate_key(key)}"
        status, data = self._request("GET", path, b"", None)
        if status != 200:
            raise StorageError(f"读取对象失败（HTTP {status}）")
        return data

    def put(self, key: str, data: bytes, content_type: str) -> str:
        validate_key(key)
        path = f"/{self.bucket}/{key}"
        status, body = self._request("PUT", path, data, content_type)
        if status == 404 and _error_code(body) == "NoSuchBucket":
            self.ensure_bucket()
            status, body = self._request("PUT", path, data, content_type)
        if status not in (200, 204):
            raise StorageError(f"上传失败（HTTP {status}）")
        return self.url_for(key)


def _error_code(body: bytes) -> str | None:
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        return None
    if root.tag.rsplit("}", 1)[-1] == "Code":
        return root.text
    return root.findtext("{*}Code")


__all__ = ["S3Storage"]
