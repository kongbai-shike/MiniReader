"""起点中文网的诚实占位渠道。

起点需要登录、受付费墙与访问控制保护。本项目不实现抓取、登录、付费或
任何绕过能力，只保留一个不可用的占位渠道，明确告知用户原因。
"""

from __future__ import annotations

from typing import Any

from .base import ChannelAdapter, ChannelCapabilities, ChannelError, ChannelManifest

COMPLIANCE_NOTE = (
    "起点读书为商业版权平台，当前无公开免授权 API；遵循版权与合规要求，"
    "本阅读器不绕过登录、DRM 或访问限制，暂标记为待官方合规接入渠道。"
)


def build_manifest() -> ChannelManifest:
    return ChannelManifest(
        id="qidian",
        name="起点中文网（仅占位）",
        version="1.0.0",
        provider="起点中文网",
        description="不可用占位渠道：不内置抓取、登录、付费或绕过访问限制的能力。",
        capabilities=ChannelCapabilities(
            search=False,
            search_by_author=False,
            book_detail=False,
            toc=False,
            chapter_content=False,
            latest_chapter=False,
            cover=False,
            requires_auth=True,
        ),
        config_schema={},
        compliance_note=COMPLIANCE_NOTE,
        available=False,
    )


class QidianPlaceholderAdapter(ChannelAdapter):
    """不可用占位适配器：所有操作都以明确的合规说明拒绝。"""

    def __init__(self, manifest: ChannelManifest | None = None, http_client: Any = None) -> None:
        super().__init__(manifest or build_manifest(), http_client)

    def search(self, query: str, *, by: str = "title", page: int = 1):
        raise ChannelError(COMPLIANCE_NOTE, "unavailable", self.id)

    def get_book_detail(self, remote_id: str):
        raise ChannelError(COMPLIANCE_NOTE, "unavailable", self.id)

    def get_chapters(self, remote_id: str):
        raise ChannelError(COMPLIANCE_NOTE, "unavailable", self.id)

    def get_chapter_content(self, remote_id: str, chapter_id: str):
        raise ChannelError(COMPLIANCE_NOTE, "unavailable", self.id)

    def get_latest_chapter(self, remote_id: str):
        raise ChannelError(COMPLIANCE_NOTE, "unavailable", self.id)


__all__ = ["QidianPlaceholderAdapter", "build_manifest", "COMPLIANCE_NOTE"]
