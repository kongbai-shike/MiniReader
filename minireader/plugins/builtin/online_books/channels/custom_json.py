"""用户自定义 JSON 书源适配器。

接口约定（均基于用户填写的 base_url）：
- GET {base_url}/search?q={query}&by={title|author}&page={page}
- GET {base_url}/books/{remote_id}
- GET {base_url}/books/{remote_id}/chapters
- GET {base_url}/books/{remote_id}/chapters/{chapter_id}

只接受 http/https 的 base_url，默认空字符串（未配置时不能检索/启用）。
"""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any, Mapping

from ..models import OnlineBookMeta, OnlineChapter
from .base import ChannelAdapter, ChannelCapabilities, ChannelError, ChannelHealth, ChannelManifest

CONFIG_SCHEMA = {
    "base_url": {
        "label": "自定义书源 API 地址",
        "default": "",
        "required": True,
        "secret": False,
        "help": "填写合法的 http/https 地址；展开后可参考接口说明。",
    }
}

COMPLIANCE_NOTE = "仅连接用户自行配置并有权访问的 JSON 接口，不内置任何绕过限制的能力。"

_CAPABILITIES = ChannelCapabilities(
    search=True,
    search_by_author=True,
    book_detail=True,
    toc=True,
    chapter_content=True,
    latest_chapter=False,
    cover=True,
    requires_auth=False,
)


def build_manifest() -> ChannelManifest:
    return ChannelManifest(
        id="custom_json",
        name="自定义 JSON 书源",
        version="1.0.0",
        provider="用户自定义",
        description="通过用户提供的 JSON HTTP 接口检索、获取目录并阅读正文。",
        capabilities=_CAPABILITIES,
        config_schema=CONFIG_SCHEMA,
        compliance_note=COMPLIANCE_NOTE,
        available=True,
    )


def _invalid(message: str, channel_id: str = "custom_json") -> ChannelError:
    return ChannelError(message, "invalid_response", channel_id)


def _join_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                name = item.get("name") or item.get("title")
                if name:
                    parts.append(str(name).strip())
            elif item:
                parts.append(str(item).strip())
        return ", ".join(part for part in parts if part)
    return str(value).strip()


def _extract_content(payload: Any, channel_id: str) -> str:
    if isinstance(payload, str):
        return payload.strip()
    if isinstance(payload, list):
        if all(isinstance(item, str) for item in payload):
            return "\n\n".join(item.strip() for item in payload if item.strip())
        raise _invalid("章节正文响应格式不正确", channel_id)
    if not isinstance(payload, Mapping):
        raise _invalid("章节正文响应格式不正确", channel_id)
    for wrapper in ("data", "chapter", "result"):
        nested = payload.get(wrapper)
        if isinstance(nested, Mapping):
            payload = nested
            break
    for key in ("content", "text", "chapter_content", "body"):
        if key in payload and payload[key] is not None:
            value = payload[key]
            if isinstance(value, str):
                return value.strip()
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                return "\n\n".join(item.strip() for item in value if item.strip())
            raise _invalid("章节正文字段格式不正确", channel_id)
    raise _invalid("章节正文响应缺少 content 字段", channel_id)


class CustomJsonAdapter(ChannelAdapter):
    """用户配置的通用 JSON 书源。"""

    def __init__(self, manifest: ChannelManifest | None = None, http_client: Any = None) -> None:
        super().__init__(manifest or build_manifest(), http_client)

    # ---- 配置校验 -----------------------------------------------------
    def initialise(self, config: Mapping[str, Any] | None = None) -> None:
        super().initialise(config)
        raw = str(self._config.get("base_url") or "").strip()
        if raw:
            parts = urllib.parse.urlsplit(raw)
            if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
                raise ChannelError("base_url 必须是合法的 http/https URL", "invalid_config", self.id)
            raw = raw.rstrip("/")
        self._config["base_url"] = raw

    def validate_config(self) -> None:
        raw = str(self._config.get("base_url") or "").strip()
        if not raw:
            raise ChannelError("自定义书源尚未配置 base_url", "invalid_config", self.id)
        parts = urllib.parse.urlsplit(raw)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            raise ChannelError("base_url 必须是合法的 http/https URL", "invalid_config", self.id)

    def _require_config(self) -> str:
        self.validate_config()
        return str(self._config.get("base_url") or "").strip().rstrip("/")

    def health_check(self) -> ChannelHealth:
        if not self._config.get("base_url"):
            return ChannelHealth(False, "unconfigured", "自定义书源尚未配置 base_url", 0)
        return super().health_check()

    # ---- 数据规范化 ---------------------------------------------------
    def _cover(self, raw: Any, base: str) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        return urllib.parse.urljoin(base + "/", text)

    def _meta_from_item(self, item: Any, base: str) -> OnlineBookMeta:
        if not isinstance(item, Mapping):
            raise _invalid("自定义书源返回的书籍数据格式不正确", self.id)
        raw_id = item.get("remote_id", item.get("id", item.get("book_id")))
        if raw_id in (None, ""):
            raise _invalid("自定义书源返回的书籍数据缺少 id/remote_id", self.id)
        title = str(item.get("title") or item.get("name") or item.get("book_name") or "").strip() or "未命名"
        author = _join_text(item.get("author", item.get("authors", item.get("writer", ""))))
        cover = item.get("cover_url", item.get("cover", item.get("image", item.get("img", ""))))
        intro_raw = item.get("intro", item.get("description", item.get("summary", item.get("desc", ""))))
        intro = intro_raw.strip() if isinstance(intro_raw, str) else _join_text(intro_raw)
        category = _join_text(item.get("category", item.get("categories", item.get("tags", ""))))
        status_raw = item.get("status", item.get("state", ""))
        status = status_raw.strip() if isinstance(status_raw, str) else _join_text(status_raw)
        latest_raw = item.get("latest_chapter", item.get("latest_chapter_title", ""))
        latest = latest_raw.strip() if isinstance(latest_raw, str) else _join_text(latest_raw)
        updated_raw = item.get("updated_at", item.get("update_time", item.get("updated", "")))
        updated = updated_raw.strip() if isinstance(updated_raw, str) else _join_text(updated_raw)
        total_raw = item.get("total_chapters", item.get("chapter_count", 0))
        try:
            total = max(0, int(total_raw or 0))
        except (TypeError, ValueError):
            total = 0
        return OnlineBookMeta(
            channel_id=self.id,
            remote_id=str(raw_id),
            title=title,
            author=author,
            cover_url=self._cover(cover, base),
            category=category,
            status=status,
            intro=intro,
            latest_chapter=latest,
            total_chapters=total,
            updated_at=updated,
        )

    def _chapter_from_item(self, item: Any, position: int) -> OnlineChapter:
        if not isinstance(item, Mapping):
            raise _invalid("自定义书源返回的章节数据格式不正确", self.id)
        raw_id = item.get("chapter_id", item.get("id", item.get("cid", item.get("chapterId"))))
        if raw_id in (None, ""):
            raise _invalid("自定义书源返回的章节数据缺少 chapter_id/id", self.id)
        title_raw = item.get("title", item.get("name", item.get("chapter_title", "")))
        title = str(title_raw).strip() if title_raw not in (None, "") else f"第 {position + 1} 章"
        raw_index = item.get("index", position)
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = position
        vip_raw = item.get("is_vip", item.get("vip", False))
        is_vip = vip_raw if isinstance(vip_raw, bool) else str(vip_raw).strip().lower() in ("1", "true", "yes")
        updated_raw = item.get("updated_at", item.get("update_time", item.get("updated", "")))
        return OnlineChapter(
            chapter_id=str(raw_id),
            title=title,
            index=index,
            is_vip=bool(is_vip),
            updated_at=str(updated_raw or ""),
        )

    @staticmethod
    def _list_from(payload: Any, keys: tuple[str, ...]) -> list[Any] | None:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, Mapping):
            for wrapper in ("data", "result"):
                nested = payload.get(wrapper)
                if isinstance(nested, list):
                    return nested
                if isinstance(nested, Mapping):
                    for key in keys:
                        value = nested.get(key)
                        if isinstance(value, list):
                            return value
            for key in keys:
                value = payload.get(key)
                if isinstance(value, list):
                    return value
        return None

    # ---- 能力实现 -----------------------------------------------------
    def _do_search(self, query: str, *, by: str = "title", page: int = 1) -> list[OnlineBookMeta]:
        base = self._require_config()
        payload = self._http_json(
            f"{base}/search",
            params={"q": query, "by": by, "page": page},
        )
        items = self._list_from(payload, ("results", "books", "items", "list"))
        if items is None:
            raise _invalid("自定义书源搜索响应缺少 results 列表", self.id)
        return [self._meta_from_item(item, base) for item in items]

    def _do_get_book_detail(self, remote_id: str) -> OnlineBookMeta:
        base = self._require_config()
        rid = self._check_remote_id(remote_id)
        payload = self._http_json(f"{base}/books/{urllib.parse.quote(rid, safe='')}")
        if isinstance(payload, Mapping):
            for wrapper in ("book", "data", "result"):
                nested = payload.get(wrapper)
                if isinstance(nested, Mapping):
                    payload = nested
                    break
        return self._meta_from_item(payload, base)

    def _do_get_chapters(self, remote_id: str) -> list[OnlineChapter]:
        base = self._require_config()
        rid = self._check_remote_id(remote_id)
        payload = self._http_json(
            f"{base}/books/{urllib.parse.quote(rid, safe='')}/chapters"
        )
        items = self._list_from(payload, ("chapters", "toc", "results", "items", "list"))
        if items is None:
            raise _invalid("自定义书源目录响应缺少 chapters 列表", self.id)
        chapters = [self._chapter_from_item(item, idx) for idx, item in enumerate(items)]
        # 若服务端重复使用章节 ID 会导致正文缓存覆盖，提前提示为非法响应。
        seen: set[str] = set()
        for chapter in chapters:
            if chapter.chapter_id in seen:
                raise _invalid("自定义书源目录包含重复的章节 ID", self.id)
            seen.add(chapter.chapter_id)
        return chapters

    def _do_get_chapter_content(self, remote_id: str, chapter_id: str) -> str:
        base = self._require_config()
        rid = self._check_remote_id(remote_id)
        cid = self._check_chapter_id(chapter_id)
        url = f"{base}/books/{urllib.parse.quote(rid, safe='')}/chapters/{urllib.parse.quote(cid, safe='')}"
        raw = self._http_text(url)
        stripped = raw.strip()
        if not stripped:
            raise ChannelError("自定义书源返回的章节正文为空", "empty_content", self.id)
        if stripped[0] in "{[\"":
            try:
                payload = json.loads(stripped)
            except ValueError:
                payload = None
            if payload is not None:
                content = _extract_content(payload, self.id)
                if not content:
                    raise ChannelError("自定义书源返回的章节正文为空", "empty_content", self.id)
                return content
        return stripped

    def _do_get_latest_chapter(self, remote_id: str) -> Any:
        raise ChannelError("自定义书源不提供最新章节接口", "not_supported", self.id)


__all__ = ["CustomJsonAdapter", "build_manifest", "CONFIG_SCHEMA"]
