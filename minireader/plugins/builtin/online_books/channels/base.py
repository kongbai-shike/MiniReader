"""在线书源的渠道底座：数据模型、异常与适配器基类。

本模块完全独立于 Qt 与宿主 UI，可单独做无头单元测试。渠道只用它描述
「能做什么、需要什么配置、如何检索与取正文」，不关心书籍文件如何落盘，
也不处理任何登录、付费或绕过访问限制的逻辑。
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping


class ChannelError(Exception):
    """带机器可读错误码的渠道异常。

    统一携带 ``code`` / ``channel_id`` / ``details``，上层可据此显示友好
    提示而不必解析异常文本；``status_code`` 在 HTTP 错误时附带状态码。
    """

    def __init__(
        self,
        message: str = "",
        code: str = "channel_error",
        channel_id: str = "",
        details: Any = None,
    ) -> None:
        text = str(message) if message not in (None, "") else str(code)
        self.message = text
        self.code = str(code or "channel_error")
        self.channel_id = str(channel_id or "")
        self.details = details
        status: int | None = None
        if isinstance(details, Mapping):
            raw_status = details.get("status")
            if isinstance(raw_status, int):
                status = raw_status
        elif isinstance(details, int):
            status = details
        self.status_code = status
        super().__init__(text)

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "channel_id": self.channel_id,
            "status_code": self.status_code,
            "details": self.details,
        }

    def __repr__(self) -> str:
        return (
            f"ChannelError(code={self.code!r}, message={self.message!r}, "
            f"channel_id={self.channel_id!r}, status_code={self.status_code!r})"
        )


@dataclass
class ChannelCapabilities:
    """渠道能力声明。默认是保守的纯文本检索/阅读能力。"""

    search: bool = True
    search_by_author: bool = False
    book_detail: bool = True
    toc: bool = True
    chapter_content: bool = True
    latest_chapter: bool = False
    cover: bool = False
    requires_auth: bool = False

    def as_dict(self) -> dict[str, bool]:
        return {
            "search": bool(self.search),
            "search_by_author": bool(self.search_by_author),
            "book_detail": bool(self.book_detail),
            "toc": bool(self.toc),
            "chapter_content": bool(self.chapter_content),
            "latest_chapter": bool(self.latest_chapter),
            "cover": bool(self.cover),
            "requires_auth": bool(self.requires_auth),
        }

    # 兼容外部按 dict 读取能力，同时保留属性访问。
    def get(self, key: str, default: Any = None) -> Any:
        return self.as_dict().get(key, default)

    def __getitem__(self, key: str) -> bool:
        return self.as_dict()[key]

    def __contains__(self, key: object) -> bool:
        return key in self.as_dict()

    def items(self):
        return self.as_dict().items()


@dataclass
class ChannelHealth:
    """最近一次渠道自检结果。

    ``latency_ms`` 是耗时毫秒数（本地自检固定为 0）；错误细节写入
    ``message``，不会向上抛出。
    """

    ok: bool = True
    status: str = "ok"
    message: str = ""
    latency_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "status": self.status,
            "message": self.message,
            "latency_ms": int(self.latency_ms or 0),
        }


def _normalise_schema(schema: Any) -> dict:
    if schema is None:
        return {}
    if isinstance(schema, Mapping):
        return copy.deepcopy(dict(schema))
    return {}


@dataclass
class ChannelManifest:
    """渠道清单。

    ``compliance_note`` 用于说明访问限制（例如「需要登录且受付费墙保护，
    不内置抓取」），``available=False`` 表示仅占位、不可实际查询。
    ``config_schema`` 每项形如
    ``{"base_url": {"label": "...", "default": "", "secret": False, "required": True}}``。
    """

    id: str = ""
    name: str = ""
    version: str = "1.0.0"
    provider: str = ""
    description: str = ""
    capabilities: ChannelCapabilities = field(default_factory=ChannelCapabilities)
    config_schema: dict = field(default_factory=dict)
    compliance_note: str = ""
    available: bool = True

    def __post_init__(self) -> None:
        self.id = str(self.id or "")
        self.name = str(self.name or "")
        self.version = str(self.version or "0.0.0")
        self.provider = str(self.provider or "")
        self.description = str(self.description or "")
        self.compliance_note = str(self.compliance_note or "")
        caps = self.capabilities
        if isinstance(caps, Mapping):
            known = ChannelCapabilities()
            self.capabilities = ChannelCapabilities(
                **{k: bool(caps.get(k, getattr(known, k))) for k in known.as_dict()}
            )
        elif not isinstance(caps, ChannelCapabilities):
            self.capabilities = ChannelCapabilities()
        self.config_schema = _normalise_schema(self.config_schema)
        self.available = bool(self.available)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "provider": self.provider,
            "description": self.description,
            "capabilities": self.capabilities.as_dict(),
            "config_schema": copy.deepcopy(self.config_schema),
            "compliance_note": self.compliance_note,
            "available": self.available,
        }


def _json_safe(value: Any) -> Any:
    """把配置规范化为可 JSON 序列化的普通对象，阻止 NaN/Infinity。"""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"数据无法序列化为合法 JSON：{exc}") from exc


class ChannelAdapter:
    """所有书源适配器的基类。

    子类在 ``__init__`` 中调用 ``super().__init__(manifest, http_client)`` 并
    实现 ``_do_search`` / ``_do_get_book_detail`` / ``_do_get_chapters`` /
    ``_do_get_chapter_content`` 即可；基类的公开方法负责能力/配置校验与
    可用性检查。正常业务失败统一抛 :class:`ChannelError`。
    """

    def __init__(self, manifest: ChannelManifest, http_client: Any = None) -> None:
        self.manifest = manifest
        self.http = http_client
        self._config: dict[str, Any] = {}
        self._initialised = False

    # ---- 元信息与配置 -------------------------------------------------
    @property
    def id(self) -> str:
        return getattr(self.manifest, "id", "")

    @property
    def config(self) -> dict[str, Any]:
        return copy.deepcopy(self._config)

    @property
    def available(self) -> bool:
        return bool(getattr(self.manifest, "available", True))

    @property
    def capabilities(self) -> ChannelCapabilities:
        caps = getattr(self.manifest, "capabilities", None)
        return caps if isinstance(caps, ChannelCapabilities) else ChannelCapabilities()

    def initialise(self, config: Mapping[str, Any] | None = None) -> None:
        """校验并应用用户配置。"""
        raw = dict(config or {})
        schema = getattr(self.manifest, "config_schema", {}) or {}
        result: dict[str, Any] = {}
        for key, desc in schema.items():
            desc = desc if isinstance(desc, Mapping) else {}
            if key in raw and raw[key] is not None:
                value = raw[key]
            else:
                value = desc.get("default", "")
            if desc.get("secret"):
                value = "" if value is None else str(value)
            result[str(key)] = copy.deepcopy(value)
        for key, value in raw.items():
            if key not in result and value is not None:
                # 旧配置或外部写入的多余键不丢弃，避免静默丢失用户数据。
                result[str(key)] = copy.deepcopy(value)
        self._config = _json_safe(result)
        self._initialised = True

    # 兼容英文拼写/旧调用。
    def initialize(self, config: Mapping[str, Any] | None = None) -> None:
        self.initialise(config)

    # ---- 基类辅助 -----------------------------------------------------
    def _check_available(self) -> None:
        if not self.available:
            note = getattr(self.manifest, "compliance_note", "") or "该渠道不可用"
            raise ChannelError(note, "unavailable", self.id)
        caps = self.capabilities
        if caps.requires_auth:
            raise ChannelError(
                getattr(self.manifest, "compliance_note", "") or "该渠道需要登录，未配置授权",
                "unavailable",
                self.id,
            )

    def _require(self, capability: str, label: str) -> None:
        self._check_available()
        if not getattr(self.capabilities, capability, False):
            raise ChannelError(f"该渠道不支持{label}", "not_supported", self.id)

    def _cfg(self, key: str, default: Any = "") -> Any:
        return self._config.get(key, default)

    def _http_json(self, url: str, *, params: Mapping[str, Any] | None = None, **kwargs):
        if self.http is None:
            raise ChannelError("没有可用的 HTTP 客户端", "network_error", self.id)
        return self.http.get_json(url, params=params, channel_id=self.id, **kwargs)

    def _http_text(self, url: str, *, params: Mapping[str, Any] | None = None, **kwargs):
        if self.http is None:
            raise ChannelError("没有可用的 HTTP 客户端", "network_error", self.id)
        return self.http.get_text(url, params=params, channel_id=self.id, **kwargs)

    def _http_bytes(self, url: str, *, params: Mapping[str, Any] | None = None, **kwargs):
        if self.http is None:
            raise ChannelError("没有可用的 HTTP 客户端", "network_error", self.id)
        return self.http.get_bytes(url, params=params, channel_id=self.id, **kwargs)

    # ---- 公开接口：统一校验能力后委托给子类 ---------------------------
    def search(self, query: str, *, by: str = "title", page: int = 1) -> list[Any]:
        self._require("search", "搜索")
        if by == "author":
            self._require("search_by_author", "按作者搜索")
        elif by != "title":
            raise ChannelError("搜索方式仅支持 title 或 author", "invalid_argument", self.id)
        text = str(query or "").strip()
        if not text:
            raise ChannelError("请输入搜索关键词", "invalid_argument", self.id)
        try:
            page_no = int(page)
        except (TypeError, ValueError) as exc:
            raise ChannelError("页码必须是正整数", "invalid_argument", self.id) from exc
        if page_no < 1:
            raise ChannelError("页码必须是正整数", "invalid_argument", self.id)
        return self._do_search(text, by=by, page=page_no)

    def get_book_detail(self, remote_id: str) -> Any:
        self._require("book_detail", "获取书籍详情")
        rid = self._check_remote_id(remote_id)
        return self._do_get_book_detail(rid)

    def get_chapters(self, remote_id: str) -> list[Any]:
        self._require("toc", "获取目录")
        rid = self._check_remote_id(remote_id)
        return self._do_get_chapters(rid)

    def get_chapter_content(self, remote_id: str, chapter_id: str) -> str:
        self._require("chapter_content", "读取正文")
        rid = self._check_remote_id(remote_id)
        cid = self._check_chapter_id(chapter_id)
        text = self._do_get_chapter_content(rid, cid)
        return "" if text is None else str(text)

    def get_latest_chapter(self, remote_id: str) -> Any:
        self._require("latest_chapter", "获取最新章节")
        rid = self._check_remote_id(remote_id)
        return self._do_get_latest_chapter(rid)

    def get_cover(self, meta_or_url: Any) -> bytes | None:
        self._check_available()
        if not self.capabilities.cover:
            return None
        url = meta_or_url
        if isinstance(meta_or_url, Mapping):
            url = meta_or_url.get("cover_url") or ""
        elif not isinstance(meta_or_url, str):
            url = getattr(meta_or_url, "cover_url", "") or ""
        if not url:
            return None
        if self.http is None:
            raise ChannelError("没有可用的 HTTP 客户端", "network_error", self.id)
        data = self.http.get_bytes(str(url), channel_id=self.id)
        return bytes(data) if data is not None else None

    def health_check(self) -> ChannelHealth:
        """本地可用性检查；不发网络请求，避免禁用或列表刷新时卡顿。"""
        if not self.available:
            note = getattr(self.manifest, "compliance_note", "") or "该渠道当前不可用"
            return ChannelHealth(False, "unavailable", note, 0)
        if self.capabilities.requires_auth:
            note = getattr(self.manifest, "compliance_note", "") or "该渠道需要登录授权"
            return ChannelHealth(False, "unavailable", note, 0)
        return ChannelHealth(True, "ok", "", 0)

    def close(self) -> None:
        """释放资源钩子；无状态的 HTTP 客户端无需释放。"""
        return None

    # ---- 子类实现 -----------------------------------------------------
    def _check_remote_id(self, remote_id: Any) -> str:
        value = str(remote_id or "").strip()
        if not value:
            raise ChannelError("缺少远程书籍 ID", "invalid_argument", self.id)
        return value

    def _check_chapter_id(self, chapter_id: Any) -> str:
        value = str(chapter_id or "").strip()
        if not value:
            raise ChannelError("缺少章节 ID", "invalid_argument", self.id)
        return value

    def _do_search(self, query: str, *, by: str = "title", page: int = 1) -> list[Any]:
        raise ChannelError("该渠道未实现搜索", "not_supported", self.id)

    def _do_get_book_detail(self, remote_id: str) -> Any:
        raise ChannelError("该渠道未实现详情查询", "not_supported", self.id)

    def _do_get_chapters(self, remote_id: str) -> list[Any]:
        raise ChannelError("该渠道未实现目录查询", "not_supported", self.id)

    def _do_get_chapter_content(self, remote_id: str, chapter_id: str) -> str:
        raise ChannelError("该渠道未实现正文读取", "not_supported", self.id)

    def _do_get_latest_chapter(self, remote_id: str) -> Any:
        raise ChannelError("该渠道未实现最新章节查询", "not_supported", self.id)


__all__ = [
    "ChannelError",
    "ChannelCapabilities",
    "ChannelHealth",
    "ChannelManifest",
    "ChannelAdapter",
]
