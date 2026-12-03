"""AWS Signature Version 4 (header-based), standard library only.

MinIO speaks the S3 API and accepts SigV4.  Implemented here so M2 adds no new
dependency; verified in tests against the published AWS documentation example.
"""

from __future__ import annotations

import hashlib
import hmac
from urllib.parse import quote


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def sign_v4(
    *,
    method: str,
    path: str,
    query: dict[str, str] | None,
    headers: dict[str, str],
    payload_sha256: str,
    access_key: str,
    secret_key: str,
    region: str,
    service: str,
    amz_date: str,
) -> str:
    """Return the value of the ``Authorization`` header.

    ``headers`` must hold every header to be signed (lower-case names are fine;
    they are normalised here) including ``host`` and ``x-amz-date``.  ``path``
    must already be URI-encoded.
    """
    date = amz_date[:8]
    normalised = {name.lower().strip(): " ".join(value.split()) for name, value in headers.items()}
    names = sorted(normalised)
    canonical_headers = "".join(f"{name}:{normalised[name]}\n" for name in names)
    signed_headers = ";".join(names)
    canonical_query = "&".join(
        f"{quote(key, safe='-_.~')}={quote(value, safe='-_.~')}"
        for key, value in sorted((query or {}).items())
    )
    canonical_request = "\n".join(
        [method, path, canonical_query, canonical_headers, signed_headers, payload_sha256]
    )
    scope = f"{date}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, sha256_hex(canonical_request.encode("utf-8"))]
    )
    key = _hmac(("AWS4" + secret_key).encode("utf-8"), date)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )


__all__ = ["sha256_hex", "sign_v4"]
