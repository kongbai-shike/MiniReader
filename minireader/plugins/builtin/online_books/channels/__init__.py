"""在线书源渠道子系统（纯 Python，无 Qt 依赖）。"""

from .base import (
    ChannelAdapter,
    ChannelCapabilities,
    ChannelError,
    ChannelHealth,
    ChannelManifest,
)
from .custom_json import CustomJsonAdapter, build_manifest as build_custom_json_manifest
from .gutendex import GutendexAdapter, build_manifest as build_gutendex_manifest, split_plain_text
from .http_client import DEFAULT_USER_AGENT, HTTPClient, HttpClient
from .legado import (
    EMPTY_SOURCES_MESSAGE as LEGADO_EMPTY_SOURCES_MESSAGE,
    LEGADO_CHANNEL_ID,
    LegadoChannelAdapter,
    build_legado_manifest,
    create_legado_adapter,
)
from .manager import STATE_FILENAME, ChannelManager, ChannelRecord
from .qidian_placeholder import (
    COMPLIANCE_NOTE as QIDIAN_COMPLIANCE_NOTE,
    QidianPlaceholderAdapter,
    build_manifest as build_qidian_manifest,
)

# 常见命名别名，便于不同调用风格。
GutendexChannel = GutendexAdapter
CustomJsonChannel = CustomJsonAdapter
QidianPlaceholderChannel = QidianPlaceholderAdapter
LegadoChannel = LegadoChannelAdapter

__all__ = [
    "ChannelError",
    "ChannelCapabilities",
    "ChannelHealth",
    "ChannelManifest",
    "ChannelAdapter",
    "HttpClient",
    "HTTPClient",
    "DEFAULT_USER_AGENT",
    "GutendexAdapter",
    "GutendexChannel",
    "CustomJsonAdapter",
    "CustomJsonChannel",
    "QidianPlaceholderAdapter",
    "QidianPlaceholderChannel",
    "LegadoChannelAdapter",
    "LegadoChannel",
    "LEGADO_CHANNEL_ID",
    "LEGADO_EMPTY_SOURCES_MESSAGE",
    "build_legado_manifest",
    "create_legado_adapter",
    "ChannelManager",
    "ChannelRecord",
    "STATE_FILENAME",
    "build_gutendex_manifest",
    "build_custom_json_manifest",
    "build_qidian_manifest",
    "split_plain_text",
    "QIDIAN_COMPLIANCE_NOTE",
]
