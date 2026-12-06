"""PRTS Wiki (prts.wiki / media.prts.wiki) asset adapter for Arknights fan dramas."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

import httpx

from app.providers.asset_source.base import (
    ArtStage,
    AssetCandidate,
    AssetKind,
    AssetSourceError,
    ImportedAsset,
)
from app.providers.image.png import parse_image_info

PRTS_API_URL = "https://prts.wiki/api.php"
PRTS_MEDIA_HOST = "media.prts.wiki"
MAX_ASSET_BYTES = 12 * 1024 * 1024
USER_AGENT = "ai-drama-arknights-importer/1.0 (+local)"

_STAGE_SUFFIX = {
    "e0": "1",
    "e2": "2",
    "skin": "skin1",
}


class PRTSAssetProvider:
    """Fetch Arknights operator sprites and AVG story backgrounds from PRTS Wiki."""

    name = "prts"

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        api_url: str = PRTS_API_URL,
        timeout_sec: float = 24.0,
    ) -> None:
        self._api_url = api_url
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout_sec,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _validate_media_url(self, url: str) -> str:
        parts = urlsplit(url.strip())
        if parts.scheme != "https" or parts.netloc != PRTS_MEDIA_HOST or parts.query:
            raise AssetSourceError(
                f"仅允许从 https://{PRTS_MEDIA_HOST} 导入 PRTS 素材：{url}",
                code="INVALID_ASSET_URL",
                status_code=400,
            )
        if not re.fullmatch(r"/[0-9a-f]/[0-9a-f]{2}/[^/]+", parts.path):
            raise AssetSourceError(
                f"无效的 PRTS 媒体文件路径：{url}",
                code="INVALID_ASSET_URL",
                status_code=400,
            )
        return parts._replace(fragment="").geturl()

    def _api_query(self, params: dict[str, str | int]) -> dict:
        query_params = {"action": "query", "format": "json", **params}
        try:
            response = self._client.get(self._api_url, params=query_params)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            raise AssetSourceError(
                f"请求 PRTS Wiki API 失败：{exc}",
                code="PRTS_UPSTREAM_ERROR",
                status_code=502,
                retryable=True,
            ) from exc
        except ValueError as exc:
            raise AssetSourceError(
                "PRTS Wiki API 返回了非法 JSON",
                code="PRTS_UPSTREAM_ERROR",
                status_code=502,
            ) from exc
        if not isinstance(payload, dict):
            raise AssetSourceError("PRTS Wiki API 响应格式异常", code="PRTS_UPSTREAM_ERROR")
        return payload

    def _lookup_file_title(self, file_title: str, kind: AssetKind) -> AssetCandidate | None:
        title = file_title if file_title.startswith(("File:", "文件:")) else f"File:{file_title}"
        payload = self._api_query(
            {"titles": title, "prop": "imageinfo", "iiprop": "url|size|mime"}
        )
        pages = (payload.get("query") or {}).get("pages") or {}
        for page in pages.values():
            if not isinstance(page, dict) or page.get("missing") is not None:
                continue
            infos = page.get("imageinfo") or []
            if not infos:
                continue
            info = infos[0]
            url = info.get("url")
            if not url:
                continue
            try:
                safe_url = self._validate_media_url(url)
            except AssetSourceError:
                continue
            return AssetCandidate(
                source=self.name,
                kind=kind,
                title=str(page.get("title") or title),
                url=safe_url,
                page_url=info.get("descriptionurl"),
                width=info.get("width"),
                height=info.get("height"),
            )
        return None

    def _list_allimages(
        self, prefix: str, kind: AssetKind, *, limit: int = 10
    ) -> list[AssetCandidate]:
        payload = self._api_query(
            {
                "list": "allimages",
                "aiprefix": prefix,
                "ailimit": max(1, min(limit, 30)),
            }
        )
        rows = (payload.get("query") or {}).get("allimages") or []
        results: list[AssetCandidate] = []
        for row in rows:
            url = row.get("url")
            if not url:
                continue
            try:
                safe_url = self._validate_media_url(url)
            except AssetSourceError:
                continue
            results.append(
                AssetCandidate(
                    source=self.name,
                    kind=kind,
                    title=str(row.get("title") or row.get("name") or ""),
                    url=safe_url,
                    page_url=row.get("descriptionurl"),
                    width=row.get("width"),
                    height=row.get("height"),
                )
            )
        return results

    def _search_files(
        self, srsearch: str, kind: AssetKind, *, limit: int = 10
    ) -> list[AssetCandidate]:
        payload = self._api_query(
            {
                "list": "search",
                "srnamespace": 6,
                "srsearch": srsearch,
                "srlimit": max(1, min(limit, 20)),
            }
        )
        hits = (payload.get("query") or {}).get("search") or []
        results: list[AssetCandidate] = []
        for hit in hits:
            title = hit.get("title")
            if not title:
                continue
            cand = self._lookup_file_title(str(title), kind)
            if cand is not None:
                results.append(cand)
        return results

    def _download_image(
        self, url: str, *, title: str, page_url: str | None = None
    ) -> ImportedAsset:
        safe_url = self._validate_media_url(url)
        try:
            with self._client.stream("GET", safe_url) as response:
                response.raise_for_status()
                chunks = bytearray()
                for chunk in response.iter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > MAX_ASSET_BYTES:
                        raise AssetSourceError(
                            f"PRTS 素材体积超过 {MAX_ASSET_BYTES // (1024 * 1024)} MiB：{safe_url}",
                            code="ASSET_TOO_LARGE",
                            status_code=400,
                        )
        except AssetSourceError:
            raise
        except httpx.HTTPError as exc:
            raise AssetSourceError(
                f"下载 PRTS 素材失败：{exc}",
                code="PRTS_DOWNLOAD_ERROR",
                status_code=502,
                retryable=True,
            ) from exc

        data = bytes(chunks)
        try:
            content_type, width, height = parse_image_info(data)
        except ValueError as exc:
            raise AssetSourceError(
                f"PRTS 返回的文件不是有效图片：{exc}",
                code="INVALID_ASSET_IMAGE",
                status_code=502,
            ) from exc

        return ImportedAsset(
            data=data,
            content_type=content_type,
            width=width,
            height=height,
            source=self.name,
            source_url=safe_url,
            title=title,
            page_url=page_url,
        )

    def search(self, kind: AssetKind, query: str, *, limit: int = 10) -> list[AssetCandidate]:
        cleaned = query.strip()
        if kind == "character":
            prefix = f"立绘_{cleaned}" if cleaned else "立绘_"
            candidates = self._list_allimages(prefix, kind, limit=limit)
            if not candidates and cleaned:
                candidates = self._search_files(f"立绘 {cleaned}", kind, limit=limit)
            return candidates

        if cleaned.lower().startswith("avg_bg"):
            prefix = cleaned
        elif cleaned:
            prefix = f"Avg_bg_{cleaned}"
        else:
            prefix = "Avg_bg_"
        candidates = self._list_allimages(prefix, kind, limit=limit)
        if not candidates and cleaned:
            candidates = self._search_files(f"Avg_bg {cleaned}", kind, limit=limit)
        return candidates

    def fetch_character_sprite(
        self,
        operator_name: str | None,
        *,
        url: str | None = None,
        stage: ArtStage = "e0",
    ) -> ImportedAsset:
        if url:
            title = operator_name or PathName.from_url(url)
            return self._download_image(url, title=title)
        cleaned = (operator_name or "").strip()
        if not cleaned:
            raise AssetSourceError(
                "必须提供干员名（operator_name）或 PRTS 图片直链（source_url）",
                code="MISSING_ASSET_QUERY",
                status_code=400,
            )

        suffix = _STAGE_SUFFIX.get(stage, "1")
        tried_titles = [f"立绘_{cleaned}_{suffix}.png"]
        if suffix != "1":
            tried_titles.append(f"立绘_{cleaned}_1.png")

        candidate: AssetCandidate | None = None
        for file_title in tried_titles:
            candidate = self._lookup_file_title(file_title, "character")
            if candidate is not None:
                break
        if candidate is None:
            matches = self._list_allimages(f"立绘_{cleaned}_", "character", limit=5)
            if matches:
                candidate = matches[0]
        if candidate is None:
            raise AssetSourceError(
                f"PRTS Wiki 未找到干员「{cleaned}」的立绘（stage={stage}）",
                code="ASSET_NOT_FOUND",
                status_code=404,
            )
        return self._download_image(
            candidate.url, title=candidate.title, page_url=candidate.page_url
        )

    def fetch_background(
        self,
        query: str | None,
        *,
        url: str | None = None,
    ) -> ImportedAsset:
        if url:
            title = query or PathName.from_url(url)
            return self._download_image(url, title=title)
        cleaned = (query or "").strip()
        if not cleaned:
            raise AssetSourceError(
                "必须提供 PRTS 背景关键词/文件名（query）或直链（source_url）",
                code="MISSING_ASSET_QUERY",
                status_code=400,
            )

        candidate: AssetCandidate | None = None
        if cleaned.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            candidate = self._lookup_file_title(cleaned, "background")
        if candidate is None:
            matches = self.search("background", cleaned, limit=5)
            if matches:
                candidate = matches[0]
        if candidate is None:
            raise AssetSourceError(
                f"PRTS Wiki 未找到匹配的 AVG 背景：「{cleaned}」",
                code="ASSET_NOT_FOUND",
                status_code=404,
            )
        return self._download_image(
            candidate.url, title=candidate.title, page_url=candidate.page_url
        )


class PathName:
    @staticmethod
    def from_url(url: str) -> str:
        tail = urlsplit(url).path.rsplit("/", 1)[-1]
        return tail or "prts_asset"
