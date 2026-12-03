"""In-memory storage for tests and offline smoke runs."""

from __future__ import annotations

from app.providers.storage.base import StorageError, validate_key


class MemoryStorage:
    def __init__(self, bucket: str = "memory-bucket") -> None:
        self.bucket = bucket
        self.objects: dict[str, tuple[bytes, str]] = {}

    def url_for(self, key: str) -> str:
        return f"s3://{self.bucket}/{validate_key(key)}"

    def put(self, key: str, data: bytes, content_type: str) -> str:
        self.objects[validate_key(key)] = (data, content_type)
        return self.url_for(key)

    def read(self, key: str) -> bytes:
        validated = validate_key(key)
        item = self.objects.get(validated)
        if item is None:
            raise StorageError(f"对象不存在：{validated}")
        return item[0]

    def close(self) -> None:
        return None


__all__ = ["MemoryStorage"]
