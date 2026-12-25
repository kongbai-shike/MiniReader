"""摸鱼网页小窗：纯 Python 插件壳，WebEngine 界面按需动态加载。

这个包的纯 Python 部分不导入 Qt 或 QtWebEngine。真正需要图形界面的
``WebReaderDialog`` 位于本包的 ``ui.web_reader_dialog`` 子模块，只在插件
入口被点击时导入；顶层 ``__init__`` 不加载 ``ui/``。
"""

from .plugin import (
    ENTRY_ID,
    ENTRY_LABEL,
    ENTRY_TOOLTIP,
    ENGINE_UNAVAILABLE_MESSAGE,
    PLUGIN_ID,
    READY_MESSAGE,
    WebReaderPlugin,
    create_plugin,
)
from .storage import (
    DEFAULT_BOOKMARKS,
    DEFAULT_OPACITY,
    OPACITY_MAX,
    OPACITY_MIN,
    default_bookmarks,
    default_config,
    is_web_url,
    normalize_opacity,
    normalize_web_url,
    sanitize_config,
)

__all__ = [
    "PLUGIN_ID",
    "ENTRY_ID",
    "ENTRY_LABEL",
    "ENTRY_TOOLTIP",
    "READY_MESSAGE",
    "ENGINE_UNAVAILABLE_MESSAGE",
    "WebReaderPlugin",
    "create_plugin",
    "DEFAULT_BOOKMARKS",
    "DEFAULT_OPACITY",
    "OPACITY_MIN",
    "OPACITY_MAX",
    "default_bookmarks",
    "default_config",
    "normalize_web_url",
    "is_web_url",
    "normalize_opacity",
    "sanitize_config",
]
