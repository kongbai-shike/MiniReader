"""在线书源渠道管理器：注册、启停、配置持久化、缓存与失败隔离。

- 内置：Gutendex（公版书公开接口）、自定义 JSON、起点占位（不可用）。
- 用户渠道：``data_dir/user_channels/*.py``，模块需提供 ``create_channel``
  等工厂之一并返回 :class:`ChannelAdapter` 实例。
- 源码/正文来自外部接口，任何异常都转成 :class:`ChannelError` 或记录到
  对应渠道的 ``last_error``/``health``，不向宿主抛出未处理异常。
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import inspect
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from ..models import OnlineBookMeta, OnlineChapter, make_online_book_id
from ..storage import ChapterCacheStore, OnlineShelfStore
from .base import (
    ChannelAdapter,
    ChannelCapabilities,
    ChannelError,
    ChannelHealth,
    ChannelManifest,
)
from .custom_json import CustomJsonAdapter
from .gutendex import GutendexAdapter
from .http_client import HttpClient
from .legado import LegadoChannelAdapter
from ..legado_store import LegadoSourceStore
from .qidian_placeholder import QidianPlaceholderAdapter

logger = logging.getLogger(__name__)

STATE_FILENAME = "channels_state.json"
USER_CHANNELS_DIRNAME = "channels"
_FACTORY_NAMES = ("create_channel", "create_adapter", "get_channel", "build_channel", "make_channel")
_SECRET_MASK = "******"


class _AttrDict(dict):
    """同时支持属性访问的字典，供 UI 以 info.enabled 或 info['enabled'] 读取。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


def _wrap_attr(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _AttrDict({str(k): _wrap_attr(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_wrap_attr(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_wrap_attr(item) for item in value)
    return value


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def _json_normalise(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"配置必须能序列化为合法 JSON：{exc}") from exc


_SECRET_KEY_HINTS = ("token", "cookie", "secret", "password", "passwd", "apikey", "api_key", "authorization")


def _is_secret_field(key: str, desc: Any) -> bool:
    if isinstance(desc, Mapping) and desc.get("secret"):
        return True
    lowered = str(key or "").strip().lower()
    return any(hint in lowered for hint in _SECRET_KEY_HINTS)


def _mask_config(manifest: ChannelManifest, config: Mapping[str, Any]) -> dict[str, Any]:
    schema = getattr(manifest, "config_schema", {}) or {}
    masked: dict[str, Any] = {}
    for key, value in (config or {}).items():
        desc = schema.get(key) if isinstance(schema, Mapping) else None
        if _is_secret_field(key, desc):
            masked[str(key)] = _SECRET_MASK if value not in (None, "") else ""
        else:
            masked[str(key)] = copy.deepcopy(value)
    return masked


class _BrokenAdapter(ChannelAdapter):
    """用户渠道加载失败时的占位适配器：所有调用都给出明确错误。"""

    def __init__(self, manifest: ChannelManifest, message: str, http_client: Any = None) -> None:
        super().__init__(manifest, http_client)
        self._message = message

    def _fail(self, *args: Any, **kwargs: Any):
        raise ChannelError(self._message, "channel_error", self.id)

    def search(self, query: str, *, by: str = "title", page: int = 1):  # type: ignore[override]
        self._fail()

    def get_book_detail(self, remote_id: str):  # type: ignore[override]
        self._fail()

    def get_chapters(self, remote_id: str):  # type: ignore[override]
        self._fail()

    def get_chapter_content(self, remote_id: str, chapter_id: str):  # type: ignore[override]
        self._fail()

    def get_latest_chapter(self, remote_id: str):  # type: ignore[override]
        self._fail()

    def get_cover(self, meta_or_url: Any):  # type: ignore[override]
        self._fail()

    def health_check(self) -> ChannelHealth:  # type: ignore[override]
        return ChannelHealth(False, "error", self._message, 0)


@dataclass
class ChannelRecord:
    """一个已注册渠道的运行时记录。"""

    manifest: ChannelManifest
    adapter: Any
    source: str = "builtin"
    path: Path | None = None
    enabled: bool = False
    config: dict = field(default_factory=dict)
    health: ChannelHealth = field(default_factory=lambda: ChannelHealth(True, "ok", ""))
    last_error: str = ""
    init_error: str = ""
    synthetic: bool = False

    @property
    def id(self) -> str:
        return self.manifest.id

    @property
    def name(self) -> str:
        return self.manifest.name

    @property
    def status(self) -> str:
        if self.synthetic or self.init_error:
            return "error"
        if not self.manifest.available:
            return "unavailable"
        if self.enabled:
            return "enabled"
        if self.last_error and self.health.status == "error":
            return "error"
        return "disabled"

    def as_public_dict(self) -> dict[str, Any]:
        caps = self.manifest.capabilities
        return {
            "id": self.manifest.id,
            "name": self.manifest.name,
            "version": self.manifest.version,
            "provider": self.manifest.provider,
            "description": self.manifest.description,
            "capabilities": caps.as_dict(),
            "config_schema": copy.deepcopy(self.manifest.config_schema),
            "compliance_note": self.manifest.compliance_note,
            "available": bool(self.manifest.available),
            "enabled": bool(self.enabled),
            "status": self.status,
            "health": self.health.as_dict(),
            "last_error": self.last_error,
            "init_error": self.init_error,
            "config": _mask_config(self.manifest, self.config),
            "source": self.source,
            "is_builtin": self.source == "builtin",
            "synthetic": self.synthetic,
            "path": str(self.path) if self.path is not None else "",
        }

    # 兼容直接按字典/属性访问返回记录。
    def __getitem__(self, key: str) -> Any:
        return self.as_public_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.as_public_dict().get(key, default)

    def keys(self):
        return self.as_public_dict().keys()

    def items(self):
        return self.as_public_dict().items()


class ChannelManager:
    """在线书源渠道管理器（无需 Qt，所有状态位于插件数据目录）。"""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        http_client: Any = None,
        cache: ChapterCacheStore | None = None,
        shelf_store: OnlineShelfStore | None = None,
        load_builtins: bool = True,
        default_http_client: Any = None,
        legado_store: LegadoSourceStore | None = None,
        timeout: float = 10.0,
        retries: int = 1,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / STATE_FILENAME
        self.user_dir = self.data_dir / USER_CHANNELS_DIRNAME
        self.user_channels_dir = self.user_dir
        self.http_client = (
            http_client
            if http_client is not None
            else HttpClient(timeout=timeout, retries=retries, backoff=0.15)
        )
        self.cache = cache if cache is not None else ChapterCacheStore(self.data_dir / "cache")
        self.shelf_store = shelf_store
        self.legado_store = legado_store if legado_store is not None else LegadoSourceStore(self.data_dir)
        self._records: "OrderedDict[str, ChannelRecord]" = OrderedDict()
        self._lock = threading.RLock()
        self._load_errors: list[dict[str, str]] = []
        self._search_cache_limit = 64
        self._search_cache: "OrderedDict[tuple, tuple[list[OnlineBookMeta], float]]" = OrderedDict()
        self._search_ttl = 300.0
        self._loaded_user_paths: set[Path] = set()
        self._closed = False
        self._state: dict[str, dict[str, Any]] = self._read_state()
        if load_builtins:
            self.register_builtin_channels(persist=False)
            # 自动扫描用户渠道目录；任何单个文件失败都在 load_user_channels
            # 内转成错误占位记录，不会向上打断管理器初始化。
            try:
                self.load_user_channels()
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("cannot scan user channels")
                self._add_load_error(self.user_dir, f"扫描用户渠道失败：{_describe(exc)}")
        try:
            self._persist_state()
        except Exception as exc:  # pragma: no cover - defensive
            self._add_load_error(self.state_path, _describe(exc))

    # ------------------------------------------------------------------ state
    @property
    def load_errors(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(item) for item in self._load_errors]

    def _add_load_error(self, file_path: Path | str, error: str) -> None:
        with self._lock:
            self._load_errors.append({"file": str(file_path), "error": str(error)})
        logger.warning("channel load error (%s): %s", file_path, error)

    def _read_state(self) -> dict[str, dict[str, Any]]:
        path = self.state_path
        if not path.exists():
            return {}
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                raw = json.load(handle)
        except (OSError, ValueError, UnicodeError) as exc:
            self._add_load_error(path, f"channels_state.json 无法读取：{_describe(exc)}")
            return {}
        if not isinstance(raw, Mapping):
            self._add_load_error(path, "channels_state.json 顶层必须是对象")
            return {}
        entries = raw.get("channels")
        if entries is None:
            # 容忍旧版/手写的平铺字典（只有值全部是对象且带 enabled/config 才接受）。
            if raw and all(isinstance(v, Mapping) for v in raw.values()):
                entries = raw
            else:
                return {}
        if not isinstance(entries, Mapping):
            self._add_load_error(path, "channels_state.json 的 channels 必须是对象")
            return {}
        result: dict[str, dict[str, Any]] = {}
        for cid, entry in entries.items():
            if not isinstance(cid, str) or not cid or not isinstance(entry, Mapping):
                continue
            enabled = entry.get("enabled")
            enabled = enabled if isinstance(enabled, bool) else False
            cfg = entry.get("config")
            if not isinstance(cfg, Mapping):
                cfg = {}
            try:
                normalized = _json_normalise(dict(cfg))
            except ValueError:
                normalized = {}
            result[cid] = {"enabled": enabled, "config": normalized if isinstance(normalized, dict) else {}}
        return result

    def _persist_state(self) -> bool:
        with self._lock:
            channels: dict[str, dict[str, Any]] = {}
            # 保留尚未加载的内置/未知条目，避免提前丢配置。
            for cid, entry in self._state.items():
                if cid not in self._records:
                    channels[cid] = copy.deepcopy(entry)
            for cid, record in self._records.items():
                if record.synthetic:
                    continue
                channels[cid] = {
                    "enabled": bool(record.enabled),
                    "config": copy.deepcopy(record.config),
                }
            payload = {"version": 1, "channels": channels}
            temp = self.state_path.with_name(
                f".{self.state_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            )
            try:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                with temp.open("w", encoding="utf-8", newline="\n") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
                    handle.flush()
                    try:
                        os.fsync(handle.fileno())
                    except OSError:
                        pass
                try:
                    os.chmod(temp, 0o600)
                except OSError:
                    pass
                os.replace(temp, self.state_path)
            except Exception as exc:
                try:
                    if temp.exists():
                        temp.unlink()
                except OSError:
                    pass
                self._add_load_error(self.state_path, f"写入渠道状态失败：{_describe(exc)}")
                return False
            self._state = copy.deepcopy(channels)
            return True

    # ------------------------------------------------------------- config tools
    @staticmethod
    def _schema_defaults(manifest: ChannelManifest) -> dict[str, Any]:
        defaults: dict[str, Any] = {}
        for key, desc in (manifest.config_schema or {}).items():
            if isinstance(desc, Mapping):
                defaults[str(key)] = copy.deepcopy(desc.get("default", ""))
            else:
                defaults[str(key)] = ""
        return defaults

    @staticmethod
    def _missing_required(manifest: ChannelManifest, config: Mapping[str, Any]) -> list[str]:
        missing: list[str] = []
        for key, desc in (manifest.config_schema or {}).items():
            if not isinstance(desc, Mapping) or not desc.get("required"):
                continue
            value = config.get(key, desc.get("default", ""))
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append(str(key))
        return missing

    @staticmethod
    def _coerce_value(key: str, value: Any, desc: Mapping[str, Any]) -> Any:
        label = str(desc.get("label") or key)
        if desc.get("secret"):
            return "" if value is None else str(value)
        default = desc.get("default")
        typ = desc.get("type")
        if typ == "int" or (typ is None and isinstance(default, int) and not isinstance(default, bool)):
            if isinstance(value, bool):
                raise ValueError(f"配置项「{label}」必须是整数")
            try:
                return int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"配置项「{label}」必须是整数") from exc
        if typ == "bool" or (typ is None and isinstance(default, bool)):
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)) and value in (0, 1):
                return bool(value)
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in ("1", "true", "yes", "on"):
                    return True
                if lowered in ("0", "false", "no", "off", ""):
                    return False
            raise ValueError(f"配置项「{label}」必须是布尔值")
        if typ in ("str", "string") or isinstance(default, str):
            return "" if value is None else str(value)
        return copy.deepcopy(value)

    def _coerce_config(
        self,
        manifest: ChannelManifest,
        base: Mapping[str, Any],
        incoming: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if incoming is not None and not isinstance(incoming, Mapping):
            raise ValueError("渠道配置必须是字典（mapping）")
        result = copy.deepcopy(dict(base or {}))
        schema = manifest.config_schema or {}
        for key, value in (incoming or {}).items():
            desc = schema.get(key) if isinstance(schema, Mapping) else None
            desc = desc if isinstance(desc, Mapping) else {}
            # 界面回传的脱敏占位符不得覆盖已保存的真实密钥。
            if _is_secret_field(str(key), desc) and isinstance(value, str) and value == _SECRET_MASK:
                continue
            result[str(key)] = self._coerce_value(str(key), value, desc)
        normalized = _json_normalise(result)
        if not isinstance(normalized, dict):
            raise ValueError("渠道配置必须是 JSON 对象")
        return normalized

    def _adapter_config(self, adapter: Any, fallback: Mapping[str, Any]) -> dict[str, Any]:
        cfg = getattr(adapter, "config", None)
        if isinstance(cfg, Mapping):
            return _json_normalise(dict(cfg))
        return copy.deepcopy(dict(fallback))

    @staticmethod
    def _call_adapter_init(adapter: Any, config: Mapping[str, Any]) -> None:
        initialise = getattr(adapter, "initialise", None)
        if not callable(initialise):
            initialise = getattr(adapter, "initialize", None)
        if not callable(initialise):
            raise ChannelError("渠道适配器缺少 initialise() 配置入口", "invalid_adapter", getattr(adapter, "id", ""))
        initialise(copy.deepcopy(dict(config)))

    def _invalidate_search_cache(self, channel_id: str | None = None) -> None:
        with self._lock:
            if channel_id is None:
                self._search_cache.clear()
            else:
                for key in [k for k in self._search_cache if k[0] == channel_id]:
                    self._search_cache.pop(key, None)

    # ------------------------------------------------------------ registration
    def register_builtin_channels(self, *, persist: bool = True) -> list[ChannelRecord]:
        """注册内置渠道（已存在的内置 id 不重复注册，避免覆盖用户状态）。"""
        factories = (
            ("gutendex", lambda: GutendexAdapter(http_client=self.http_client)),
            ("custom_json", lambda: CustomJsonAdapter(http_client=self.http_client)),
            ("qidian", lambda: QidianPlaceholderAdapter(http_client=self.http_client)),
            (
                "legado",
                lambda: LegadoChannelAdapter(
                    http_client=self.http_client, store=self.legado_store
                ),
            ),
        )
        created: list[ChannelRecord] = []
        with self._lock:
            for name, factory in factories:
                try:
                    adapter = factory()
                except Exception as exc:
                    self._add_load_error(f"builtin:{name}", _describe(exc))
                    continue
                manifest = getattr(adapter, "manifest", None)
                cid = getattr(manifest, "id", name)
                if cid in self._records:
                    continue
                if self.register_channel(
                    adapter,
                    source="builtin",
                    persist=False,
                    default_enabled=(cid == "legado"),
                ):
                    record = self._records.get(cid)
                    if record is not None:
                        created.append(record)
            if persist:
                self._persist_state()
        return created

    def register_channel(
        self,
        adapter: Any,
        *,
        source: str = "builtin",
        path: Path | str | None = None,
        replace: bool = False,
        persist: bool = True,
        default_enabled: bool = False,
        _persist: bool | None = None,
    ) -> bool:
        """注册一个渠道适配器；初始化失败也会留下可诊断的 error 记录。"""
        if _persist is not None:
            persist = _persist
        source = source if source in ("builtin", "user") else "builtin"
        path_obj = Path(path) if path is not None else None
        with self._lock:
            manifest = getattr(adapter, "manifest", None)
            if not isinstance(manifest, ChannelManifest):
                self._add_load_error(path_obj or source, "适配器缺少 ChannelManifest")
                return False
            cid = str(manifest.id or "")
            if not cid or ":" in cid or not re.fullmatch(r"[A-Za-z0-9_-]+", cid):
                self._add_load_error(path_obj or cid or source, f"渠道 id 非法：{cid!r}")
                return False
            if cid in self._records and not replace:
                self._add_load_error(path_obj or cid, f"渠道 id 重复：{cid}")
                return False
            saved = self._state.get(cid) if isinstance(self._state.get(cid), Mapping) else None
            defaults = self._schema_defaults(manifest)
            saved_cfg = saved.get("config", {}) if isinstance(saved, Mapping) else {}
            try:
                effective = self._coerce_config(manifest, defaults, saved_cfg if isinstance(saved_cfg, Mapping) else {})
            except Exception as exc:
                self._add_load_error(path_obj or cid, f"渠道配置无效：{_describe(exc)}")
                return False
            try:
                self._call_adapter_init(adapter, effective)
            except Exception as exc:
                message = f"渠道初始化失败：{_describe(exc)}"
                record = ChannelRecord(
                    manifest=manifest,
                    adapter=adapter,
                    source=source,
                    path=path_obj,
                    enabled=False,
                    config=effective,
                    health=ChannelHealth(False, "error", message, 0),
                    last_error=message,
                    init_error=message,
                )
                self._records[cid] = record
                self._state[cid] = {"enabled": False, "config": copy.deepcopy(effective)}
                self._invalidate_search_cache(cid)
                self._add_load_error(path_obj or cid, message)
                if persist:
                    self._persist_state()
                return False
            actual_config = self._adapter_config(adapter, effective)
            saved_enabled = (
                bool(saved.get("enabled"))
                if isinstance(saved, Mapping) and isinstance(saved.get("enabled"), bool)
                else bool(default_enabled)
            )
            enabled = saved_enabled and bool(manifest.available)
            last_error = ""
            init_error = ""
            health: ChannelHealth
            missing = self._missing_required(manifest, actual_config)
            if not manifest.available:
                note = manifest.compliance_note or "该渠道当前不可用"
                enabled = False
                last_error = note
                health = ChannelHealth(False, "unavailable", note, 0)
            elif enabled and missing:
                enabled = False
                last_error = "缺少必填配置：" + ", ".join(missing)
                health = ChannelHealth(False, "error", last_error, 0)
            elif enabled:
                health = ChannelHealth(True, "ok", "", 0)
            else:
                health = ChannelHealth(False, "disabled", "", 0)
            record = ChannelRecord(
                manifest=manifest,
                adapter=adapter,
                source=source,
                path=path_obj,
                enabled=enabled,
                config=actual_config,
                health=health,
                last_error=last_error,
                init_error=init_error,
            )
            self._records[cid] = record
            self._state[cid] = {"enabled": enabled, "config": copy.deepcopy(actual_config)}
            self._invalidate_search_cache(cid)
            if persist:
                self._persist_state()
            return True

    # Backwards-friendly alias.
    add_channel = register_channel
    register_adapter = register_channel

    def unregister_channel(self, channel_id: str) -> bool:
        cid = str(channel_id or "")
        with self._lock:
            record = self._records.pop(cid, None)
            if record is None:
                return False
            try:
                close = getattr(record.adapter, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
            self._state.pop(cid, None)
            self._invalidate_search_cache(cid)
            self._persist_state()
            return True

    # ------------------------------------------------------------ user channels
    _FACTORY_NAMES = _FACTORY_NAMES

    def _unique_error_id(self, stem: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_") or "user_channel"
        if not base or base[0].isdigit():
            base = "user_" + base
        base = base[:48]
        candidate = base
        counter = 1
        while candidate in self._records or candidate in ("gutendex", "custom_json", "qidian", "legado"):
            candidate = f"{base}_err{counter if counter > 1 else ''}"
            counter += 1
        return candidate

    def _record_user_failure(self, path: Path, message: str) -> ChannelRecord:
        with self._lock:
            # 同一个文件的旧失败占位先移除，避免重复加载时堆积。
            for old_id, old in list(self._records.items()):
                if old.synthetic and old.path == path:
                    self._records.pop(old_id, None)
            cid = self._unique_error_id(path.stem)
            manifest = ChannelManifest(
                id=cid,
                name=f"{path.name}（加载失败）",
                version="0.0.0",
                provider="用户书源",
                description="用户书源加载失败，详见 last_error。",
                capabilities=ChannelCapabilities(
                    search=False,
                    search_by_author=False,
                    book_detail=False,
                    toc=False,
                    chapter_content=False,
                    latest_chapter=False,
                    cover=False,
                    requires_auth=False,
                ),
                config_schema={},
                compliance_note=message,
                available=False,
            )
            adapter = _BrokenAdapter(manifest, message, self.http_client)
            record = ChannelRecord(
                manifest=manifest,
                adapter=adapter,
                source="user",
                path=path,
                enabled=False,
                config={},
                health=ChannelHealth(False, "error", message, 0),
                last_error=message,
                init_error=message,
                synthetic=True,
            )
            self._records[cid] = record
            self._add_load_error(path, message)
            return record

    def _factory_callable(self, module: Any) -> Callable[..., Any] | None:
        for name in self._FACTORY_NAMES:
            candidate = getattr(module, name, None)
            if callable(candidate):
                return candidate
        return None

    def _invoke_factory(self, factory: Callable[..., Any]) -> Any:
        try:
            signature = inspect.signature(factory)
        except (TypeError, ValueError):
            return factory()
        params = list(signature.parameters.values())
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
            return factory(http_client=self.http_client)
        if any(p.name == "http_client" and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY) for p in params):
            return factory(http_client=self.http_client)
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        required_pos = [p for p in positional if p.default is inspect.Parameter.empty]
        if len(required_pos) >= 1:
            return factory(self.http_client)
        if len(positional) == 1 and any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
            return factory(self.http_client)
        return factory()

    def _load_user_file(self, path: Path) -> ChannelRecord | None:
        """动态导入单个用户渠道文件；任何失败都转为占位错误记录。"""
        module_name = f"minireader_user_channel_{hashlib.sha1(str(path).encode('utf-8', 'replace')).hexdigest()[:12]}_{time.time_ns()}"
        module = None
        try:
            spec = importlib.util.spec_from_file_location(module_name, str(path))
            if spec is None or spec.loader is None:
                raise ImportError("无法为该文件创建模块加载器")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            message = f"用户渠道模块加载失败：{_describe(exc)}"
            logger.warning("%s (%s)", message, path)
            return self._record_user_failure(path, message)
        try:
            factory = self._factory_callable(module)
            if factory is None:
                raise AttributeError("未提供 create_channel()/create_adapter() 工厂函数")
            adapter = self._invoke_factory(factory)
            manifest = getattr(adapter, "manifest", None)
            if not isinstance(manifest, ChannelManifest):
                raise TypeError("工厂返回值缺少 ChannelManifest")
            if not callable(getattr(adapter, "initialise", None)) and not callable(getattr(adapter, "initialize", None)):
                raise TypeError("工厂返回值不是有效的渠道适配器（缺少 initialise）")
            cid = str(manifest.id or "")
            with self._lock:
                existing = self._records.get(cid)
            if existing is not None and existing.path == path and existing.source == "user":
                return existing
            ok = self.register_channel(adapter, source="user", path=path)
            with self._lock:
                record = self._records.get(cid)
                if ok and record is not None:
                    self._loaded_user_paths.add(path)
                    return record
                # 初始化失败也已留下 error 记录（带 last_error），视作已加载文件。
                if record is not None and record.source == "user" and record.path == path and record.init_error:
                    self._loaded_user_paths.add(path)
                    return record
            reason = "用户渠道注册失败（id 重复或清单非法）"
            for item in reversed(self._load_errors):
                if item.get("file") in (str(path), cid):
                    reason = item.get("error", reason)
                    break
            return self._record_user_failure(path, reason)
        except Exception as exc:
            message = f"用户渠道初始化失败：{_describe(exc)}"
            logger.warning("%s (%s)", message, path)
            return self._record_user_failure(path, message)
        finally:
            # 移除临时模块名，避免 spec_from_file_location 每次加载造成 sys.modules 泄漏。
            sys.modules.pop(module_name, None)

    def load_user_channels(self, *, reload: bool = False) -> list[ChannelRecord]:
        """扫描 user_channels 目录下的 .py 文件并逐个隔离加载。"""
        loaded: list[ChannelRecord] = []
        directory = self.user_dir
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._add_load_error(directory, f"无法创建用户书源目录：{_describe(exc)}")
            return loaded
        try:
            files = sorted(
                (p for p in directory.iterdir() if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")),
                key=lambda p: p.name.lower(),
            )
        except OSError as exc:
            self._add_load_error(directory, f"无法读取用户书源目录：{_describe(exc)}")
            return loaded
        created_any = False
        for path in files:
            if not reload and path in self._loaded_user_paths:
                continue
            if reload and path in self._loaded_user_paths:
                with self._lock:
                    for old_id, old in list(self._records.items()):
                        if old.source == "user" and old.path == path:
                            self._records.pop(old_id, None)
                            self._state.pop(old_id, None)
                    self._invalidate_search_cache()
                self._loaded_user_paths.discard(path)
            record = self._load_user_file(path)
            if record is not None:
                loaded.append(record)
                created_any = True
        if created_any:
            self._persist_state()
        return loaded

    # ---------------------------------------------------------------- listing
    def get_channel(self, channel_id: str) -> ChannelRecord | None:
        with self._lock:
            return self._records.get(str(channel_id or ""))

    get_record = get_channel

    def get_adapter(self, channel_id: str) -> Any:
        record = self.get_channel(channel_id)
        return record.adapter if record is not None else None

    def list_channels(self, include_disabled: bool = True) -> list[_AttrDict]:
        with self._lock:
            records = [r for r in self._records.values() if include_disabled or r.enabled]
            return [_wrap_attr(r.as_public_dict()) for r in records]

    list_channel_info = list_channels

    def __len__(self) -> int:
        with self._lock:
            return len(self._records)

    def __contains__(self, channel_id: object) -> bool:
        with self._lock:
            return str(channel_id) in self._records

    # --------------------------------------------------------- enable/disable
    def enable_channel(self, channel_id: str) -> bool:
        cid = str(channel_id or "")
        with self._lock:
            record = self._records.get(cid)
            if record is None:
                self._add_load_error(cid, f"未知渠道：{cid}")
                return False
            if record.synthetic or record.init_error:
                return False
            manifest = record.manifest
            if not manifest.available:
                note = manifest.compliance_note or "该渠道当前不可用"
                record.enabled = False
                record.last_error = note
                record.health = ChannelHealth(False, "unavailable", note, 0)
                self._persist_state()
                return False
            missing = self._missing_required(manifest, record.config)
            if missing:
                message = "缺少必填配置：" + ", ".join(missing)
                record.enabled = False
                record.last_error = message
                record.health = ChannelHealth(False, "error", message, 0)
                self._persist_state()
                return False
            try:
                self._call_adapter_init(record.adapter, record.config)
            except Exception as exc:
                message = f"启用渠道失败：{_describe(exc)}"
                record.enabled = False
                record.last_error = message
                record.health = ChannelHealth(False, "error", message, 0)
                self._persist_state()
                return False
            record.enabled = True
            record.last_error = ""
            record.health = ChannelHealth(True, "ok", "", 0)
            self._state[cid] = {"enabled": True, "config": copy.deepcopy(record.config)}
            self._invalidate_search_cache(cid)
            self._persist_state()
            return True

    def disable_channel(self, channel_id: str) -> bool:
        cid = str(channel_id or "")
        with self._lock:
            record = self._records.get(cid)
            if record is None:
                return False
            if record.synthetic:
                return False
            record.enabled = False
            if record.init_error:
                # 保留初始化错误的诊断信息。
                record.health = ChannelHealth(False, "error", record.init_error, 0)
            elif not record.manifest.available:
                note = record.manifest.compliance_note or "该渠道当前不可用"
                record.last_error = note
                record.health = ChannelHealth(False, "unavailable", note, 0)
            else:
                record.last_error = ""
                record.health = ChannelHealth(False, "disabled", "", 0)
            self._state[cid] = {"enabled": False, "config": copy.deepcopy(record.config)}
            self._invalidate_search_cache(cid)
            self._persist_state()
            return True

    def is_enabled(self, channel_id: str) -> bool:
        record = self.get_channel(channel_id)
        return bool(record is not None and record.enabled)

    def configure_channel(
        self,
        channel_id: str,
        config: Mapping[str, Any],
        *,
        enabled: bool | None = None,
    ) -> bool:
        """校验并保存配置（只更新传入的键）；无效配置抛 ChannelError 且不改状态。"""
        cid = str(channel_id or "")
        with self._lock:
            record = self._records.get(cid)
            if record is None:
                raise ChannelError(f"未知渠道：{cid}", "channel_not_found", cid)
            if record.synthetic:
                raise ChannelError(record.last_error or "渠道加载失败，无法配置", "channel_error", cid)
            if not isinstance(config, Mapping):
                raise ChannelError("渠道配置必须是字典", "invalid_config", cid)
            try:
                effective = self._coerce_config(record.manifest, record.config, config)
            except Exception as exc:
                raise ChannelError(f"渠道配置无效：{exc}", "invalid_config", cid) from exc
            # 先在适配器上试初始化；失败时恢复旧配置，再抛错且不改记录。
            old_adapter_config = copy.deepcopy(record.config)
            try:
                self._call_adapter_init(record.adapter, effective)
            except Exception as exc:
                try:
                    self._call_adapter_init(record.adapter, old_adapter_config)
                except Exception:
                    pass
                if isinstance(exc, ChannelError):
                    raise
                raise ChannelError(f"渠道配置无效：{_describe(exc)}", "invalid_config", cid) from exc
            actual = self._adapter_config(record.adapter, effective)
            if record.init_error:
                # 修正配置后清掉此前的初始化错误，允许后续显式启用。
                record.init_error = ""
                record.enabled = False
            record.config = actual
            was_enabled = bool(record.enabled)
            record.last_error = ""
            health: ChannelHealth = ChannelHealth(False, "disabled", "", 0)
            pending_error: ChannelError | None = None
            if not record.manifest.available:
                note = record.manifest.compliance_note or "该渠道当前不可用"
                record.enabled = False
                record.last_error = note
                health = ChannelHealth(False, "unavailable", note, 0)
                if enabled is True:
                    pending_error = ChannelError(note, "unavailable", cid)
            else:
                missing = self._missing_required(record.manifest, actual)
                if missing:
                    message = "缺少必填配置：" + ", ".join(missing)
                    record.enabled = False
                    record.last_error = message
                    health = ChannelHealth(False, "error", message, 0)
                    if enabled is True:
                        pending_error = ChannelError(message, "invalid_config", cid)
                elif enabled is True:
                    record.enabled = True
                    health = ChannelHealth(True, "ok", "", 0)
                elif enabled is False:
                    record.enabled = False
                elif was_enabled:
                    # 保持原有启用状态。
                    record.enabled = True
                    health = ChannelHealth(True, "ok", "", 0)
                else:
                    record.enabled = False
            record.health = health
            self._state[cid] = {"enabled": bool(record.enabled), "config": copy.deepcopy(record.config)}
            self._invalidate_search_cache(cid)
            self._persist_state()
            if pending_error is not None:
                raise pending_error
            return True

    # ---------------------------------------------------------------- health
    def check_channel(self, channel_id: str) -> ChannelHealth:
        cid = str(channel_id or "")
        record = self.get_channel(cid)
        if record is None:
            return ChannelHealth(False, "error", f"未知渠道：{cid}", 0)
        try:
            health = record.adapter.health_check()
            if not isinstance(health, ChannelHealth):
                health = ChannelHealth(bool(health), "ok" if health else "error", "")
        except Exception as exc:
            health = ChannelHealth(False, "error", f"健康检查失败：{_describe(exc)}", 0)
        with self._lock:
            record.health = health
            if health.ok:
                if not record.enabled:
                    # 禁用渠道的实际可用性检查失败不影响健康结果，但列表显示 disabled。
                    pass
                elif health.status == "ok":
                    record.last_error = ""
            else:
                record.last_error = health.message
        return health

    def check_channels(self) -> dict[str, ChannelHealth]:
        result: dict[str, ChannelHealth] = {}
        with self._lock:
            ids = list(self._records.keys())
        for cid in ids:
            result[cid] = self.check_channel(cid)
        return result

    # -------------------------------------------------------------- dispatch
    def _require_enabled(self, channel_id: str) -> ChannelRecord:
        cid = str(channel_id or "")
        record = self.get_channel(cid)
        if record is None:
            raise ChannelError(f"未知渠道：{cid}", "channel_not_found", cid)
        if record.synthetic or record.init_error:
            raise ChannelError(record.last_error or record.init_error or "渠道加载失败", "channel_error", cid)
        if not record.manifest.available:
            raise ChannelError(
                record.manifest.compliance_note or "该渠道当前不可用",
                "unavailable",
                cid,
            )
        if not record.enabled:
            raise ChannelError(f"渠道未启用：{cid}", "channel_disabled", cid)
        return record

    def _mark_error(self, record: ChannelRecord, exc: BaseException) -> str:
        message = _describe(exc) if not isinstance(exc, ChannelError) else exc.message
        with self._lock:
            record.last_error = message
            record.health = ChannelHealth(False, "error", message, 0)
        return message

    def _mark_ok(self, record: ChannelRecord) -> None:
        with self._lock:
            if record.enabled:
                record.last_error = ""
                record.health = ChannelHealth(True, "ok", "", 0)

    def _coerce_meta(self, item: Any, channel_id: str, exc: BaseException | None = None) -> OnlineBookMeta:
        try:
            if isinstance(item, OnlineBookMeta):
                if item.channel_id == channel_id:
                    return item
                data = item.to_dict()
                data["channel_id"] = channel_id
                return OnlineBookMeta.from_dict(data)
            if isinstance(item, Mapping):
                data = dict(item)
                data["channel_id"] = channel_id
                if not data.get("remote_id") and data.get("id") is not None:
                    raw_id = str(data["id"])
                    # 仅当 id 不是 ol:... 形式时当 remote_id 使用。
                    if not raw_id.startswith("ol:"):
                        data["remote_id"] = raw_id
                return OnlineBookMeta.from_dict(data)
            return OnlineBookMeta.from_dict(item)
        except Exception as inner:
            raise ChannelError(
                f"渠道返回的书籍元数据不合法：{_describe(inner)}",
                "invalid_response",
                channel_id,
            ) from inner

    def _coerce_chapters(self, items: Any, channel_id: str) -> list[OnlineChapter]:
        if items is None or isinstance(items, (str, bytes, Mapping)):
            raise ChannelError("渠道返回的目录格式不正确", "invalid_response", channel_id)
        try:
            raw_items = list(items)
        except TypeError as exc:
            raise ChannelError("渠道返回的目录格式不正确", "invalid_response", channel_id) from exc
        chapters: list[OnlineChapter] = []
        for pos, item in enumerate(raw_items):
            try:
                chapter = item if isinstance(item, OnlineChapter) else OnlineChapter.from_dict(item, default_index=pos)
            except Exception as exc:
                raise ChannelError(
                    f"渠道返回的章节数据不合法：{_describe(exc)}",
                    "invalid_response",
                    channel_id,
                ) from exc
            if not chapter.chapter_id:
                chapter = OnlineChapter(
                    chapter_id=f"index:{pos}",
                    title=chapter.title,
                    index=chapter.index,
                    is_vip=chapter.is_vip,
                    updated_at=chapter.updated_at,
                )
            chapters.append(chapter)
        return chapters

    def _cache_search_get(self, key: tuple) -> list[OnlineBookMeta] | None:
        with self._lock:
            item = self._search_cache.get(key)
            if item is None:
                return None
            values, created = item
            if time.time() - created > self._search_ttl:
                self._search_cache.pop(key, None)
                return None
            self._search_cache.move_to_end(key)
            return copy.deepcopy(values)

    def _cache_search_put(self, key: tuple, values: list[OnlineBookMeta]) -> None:
        if self._search_cache_limit <= 0:
            return
        with self._lock:
            self._search_cache[key] = (copy.deepcopy(values), time.time())
            self._search_cache.move_to_end(key)
            while len(self._search_cache) > self._search_cache_limit:
                self._search_cache.popitem(last=False)

    def clear_search_cache(self) -> None:
        self._invalidate_search_cache()

    def search(
        self,
        query: str,
        *,
        by: str = "title",
        page: int = 1,
        channel_ids: Any = None,
        channel_id: str | None = None,
        use_cache: bool = True,
    ) -> list[OnlineBookMeta]:
        """聚合检索已启用渠道；单渠道失败只影响自身并记录 last_error。"""
        text = str(query or "").strip()
        if not text:
            raise ChannelError("请输入搜索关键词", "invalid_argument", channel_id or "")
        if by not in ("title", "author"):
            raise ChannelError("搜索方式仅支持 title 或 author", "invalid_argument", channel_id or "")
        try:
            page_no = int(page)
        except (TypeError, ValueError) as exc:
            raise ChannelError("页码必须是正整数", "invalid_argument", channel_id or "") from exc
        if page_no < 1:
            raise ChannelError("页码必须是正整数", "invalid_argument", channel_id or "")
        # channel_ids 是任务书约定的聚合过滤参数；channel_id 保留为单渠道兼容写法。
        requested: list[str] | None = None
        raw_ids = channel_ids if channel_ids is not None else channel_id
        if raw_ids is not None:
            if isinstance(raw_ids, str):
                requested = [raw_ids] if raw_ids.strip() else []
            else:
                try:
                    requested = [str(x) for x in raw_ids if str(x).strip()]
                except TypeError as exc:
                    raise ChannelError("channel_ids 必须是渠道 ID 列表", "invalid_argument", "") from exc
            # 去重并保持顺序。
            requested = list(dict.fromkeys(requested))
        explicit = requested is not None
        records: list[ChannelRecord] = []
        setup_errors: list[tuple[ChannelRecord, ChannelError]] = []
        if explicit:
            for cid in requested:
                try:
                    record = self._require_enabled(cid)
                except ChannelError as exc:
                    # 显式指定的坏渠道按单渠道失败处理；仅当没有任何可用渠道时上抛。
                    found = self._records.get(cid)
                    if found is not None:
                        setup_errors.append((found, exc))
                    if len(requested) == 1:
                        raise
                    continue
                if not self._search_capable(record, by):
                    err = ChannelError("该渠道不支持当前检索方式", "not_supported", cid)
                    if len(requested) == 1:
                        raise err
                    setup_errors.append((record, err))
                    continue
                records.append(record)
            if not records:
                if setup_errors:
                    raise setup_errors[0][1]
                raise ChannelError("没有已启用的在线书源", "no_enabled_channels", "")
        else:
            with self._lock:
                candidates = [
                    r for r in self._records.values()
                    if r.enabled and not r.synthetic and not r.init_error and r.manifest.available
                ]
            records = [r for r in candidates if self._search_capable(r, by)]
            if not records:
                if candidates:
                    raise ChannelError("没有支持当前检索方式的在线书源", "not_supported", "")
                raise ChannelError("没有已启用的在线书源", "no_enabled_channels", "")
        results: list[OnlineBookMeta] = []
        errors: list[tuple[ChannelRecord, ChannelError]] = []
        success_count = 0
        for record in records:
            cid = record.id
            key = (cid, by, text, page_no)
            try:
                cached = self._cache_search_get(key) if use_cache else None
                if cached is not None:
                    values = cached
                else:
                    raw = record.adapter.search(text, by=by, page=page_no)
                    if raw is None:
                        raw = []
                    if isinstance(raw, (str, bytes, Mapping)):
                        raise ChannelError("渠道返回的搜索结果格式不正确", "invalid_response", cid)
                    values = [self._coerce_meta(item, cid) for item in raw]
                    if use_cache:
                        self._cache_search_put(key, values)
                self._mark_ok(record)
                results.extend(values)
                success_count += 1
            except Exception as exc:
                channel_exc = exc if isinstance(exc, ChannelError) else ChannelError(
                    f"渠道搜索失败：{_describe(exc)}", "channel_error", cid
                )
                self._mark_error(record, channel_exc if isinstance(exc, ChannelError) else exc)
                errors.append((record, channel_exc))
                # 不中断其他渠道。
                continue
        if success_count == 0 and errors:
            if len(errors) == 1:
                raise errors[0][1]
            summary = "；".join(f"{r.id}: {e.message}" for r, e in errors)
            raise ChannelError(f"全部渠道检索失败：{summary}", "all_channels_failed", "")
        return results

    @staticmethod
    def _search_capable(record: ChannelRecord, by: str) -> bool:
        caps = getattr(record.manifest, "capabilities", None)
        if caps is None or not getattr(caps, "search", False):
            return False
        if by == "author":
            return bool(getattr(caps, "search_by_author", False))
        return True

    def get_book_detail(self, channel_id: str, remote_id: str) -> OnlineBookMeta:
        record = self._require_enabled(channel_id)
        cid = record.id
        if not getattr(record.manifest.capabilities, "book_detail", False):
            raise ChannelError("该渠道不支持获取书籍详情", "not_supported", cid)
        try:
            raw = record.adapter.get_book_detail(str(remote_id))
            if raw is None:
                raise ChannelError("渠道未返回书籍详情", "invalid_response", cid)
            meta = self._coerce_meta(raw, cid)
            self._mark_ok(record)
            return meta
        except Exception as exc:
            self._mark_error(record, exc)
            if isinstance(exc, ChannelError):
                raise
            raise ChannelError(f"获取书籍详情失败：{_describe(exc)}", "channel_error", cid) from exc

    def get_chapters(
        self,
        channel_id: str,
        remote_id: str,
        *,
        use_cache: bool = True,
    ) -> list[OnlineChapter]:
        record = self._require_enabled(channel_id)
        cid = record.id
        rid = str(remote_id or "").strip()
        if not rid:
            raise ChannelError("缺少远程书籍 ID", "invalid_argument", cid)
        book_id = make_online_book_id(cid, rid)
        if not getattr(record.manifest.capabilities, "toc", False):
            raise ChannelError("该渠道不支持获取目录", "not_supported", cid)
        if use_cache:
            try:
                cached = self.cache.get_toc(book_id)
            except Exception:
                cached = None
            if cached is not None:
                self._mark_ok(record)
                return list(cached)
        try:
            raw = record.adapter.get_chapters(rid)
            chapters = self._coerce_chapters(raw, cid)
        except Exception as exc:
            self._mark_error(record, exc)
            if isinstance(exc, ChannelError):
                raise
            raise ChannelError(f"获取目录失败：{_describe(exc)}", "channel_error", cid) from exc
        try:
            self.cache.put_toc(book_id, chapters)
        except Exception as cache_exc:
            logger.warning("缓存目录失败 %s: %s", book_id, cache_exc)
        self._mark_ok(record)
        return list(chapters)

    get_toc = get_chapters
    fetch_toc = get_chapters

    def get_chapter_content(
        self,
        channel_id: str,
        remote_id: str,
        chapter_id: str,
        *,
        use_cache: bool = True,
    ) -> str:
        record = self._require_enabled(channel_id)
        cid = record.id
        rid = str(remote_id or "").strip()
        chid = str(chapter_id or "").strip()
        if not rid:
            raise ChannelError("缺少远程书籍 ID", "invalid_argument", cid)
        if not chid:
            raise ChannelError("缺少章节 ID", "invalid_argument", cid)
        book_id = make_online_book_id(cid, rid)
        if not getattr(record.manifest.capabilities, "chapter_content", False):
            raise ChannelError("该渠道不支持获取章节正文", "not_supported", cid)
        if use_cache:
            try:
                cached = self.cache.get_chapter(book_id, chid)
            except Exception:
                cached = None
            if cached is not None:
                self._mark_ok(record)
                return cached
        try:
            text = record.adapter.get_chapter_content(rid, chid)
            if isinstance(text, (bytes, bytearray)):
                try:
                    text = bytes(text).decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ChannelError("章节正文不是合法的 UTF-8", "invalid_response", cid) from exc
            if text is None:
                raise ChannelError("渠道返回空章节正文", "empty_content", cid)
            text = str(text)
            if not text.strip():
                raise ChannelError("渠道返回空章节正文", "empty_content", cid)
        except Exception as exc:
            self._mark_error(record, exc)
            if isinstance(exc, ChannelError):
                raise
            raise ChannelError(f"获取章节正文失败：{_describe(exc)}", "channel_error", cid) from exc
        try:
            self.cache.put_chapter(book_id, chid, text)
        except Exception as cache_exc:
            logger.warning("缓存正文失败 %s/%s: %s", book_id, chid, cache_exc)
        self._mark_ok(record)
        return text

    fetch_chapter = get_chapter_content
    get_chapter = get_chapter_content
    fetch_book_detail = get_book_detail
    fetch_chapters = get_chapters
    fetch_chapter_content = get_chapter_content

    def get_latest_chapter(self, channel_id: str, remote_id: str) -> OnlineChapter | None:
        """获取最新章节；仅在渠道声明支持时调用适配器。"""
        record = self._require_enabled(channel_id)
        cid = record.id
        if not getattr(record.manifest.capabilities, "latest_chapter", False):
            raise ChannelError("该渠道不支持获取最新章节", "not_supported", cid)
        rid = str(remote_id or "").strip()
        if not rid:
            raise ChannelError("缺少远程书籍 ID", "invalid_argument", cid)
        try:
            raw = record.adapter.get_latest_chapter(rid)
            if raw is None:
                self._mark_ok(record)
                return None
            if isinstance(raw, OnlineChapter):
                chapter = raw
            elif isinstance(raw, Mapping):
                chapter = OnlineChapter.from_dict(raw)
            else:
                raise ChannelError("渠道返回的最新章节格式不正确", "invalid_response", cid)
            self._mark_ok(record)
            return chapter
        except Exception as exc:
            self._mark_error(record, exc)
            if isinstance(exc, ChannelError):
                raise
            raise ChannelError(f"获取最新章节失败：{_describe(exc)}", "channel_error", cid) from exc

    fetch_latest_chapter = get_latest_chapter

    # ------------------------------------------------------------------ cover
    def _cover_cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8", "replace")).hexdigest()
        return self.cache.cache_dir / "covers" / (digest + ".img")

    def get_cover(
        self,
        channel_id: str | OnlineBookMeta,
        remote_id: str | OnlineBookMeta | None = None,
        *,
        cover_url: str | None = None,
        use_cache: bool = True,
    ) -> bytes | None:
        """获取封面（可选磁盘缓存）；渠道声明不支持或没有封面时返回 None。"""
        if not isinstance(channel_id, str):
            meta = channel_id
            channel_id = str(getattr(meta, "channel_id", "") or "")
            if remote_id is None or isinstance(remote_id, str):
                remote_id = str(getattr(meta, "remote_id", "") or remote_id or "")
            cover_url = cover_url if cover_url is not None else str(getattr(meta, "cover_url", "") or "")
        elif isinstance(remote_id, OnlineBookMeta):
            meta = remote_id
            remote_id = meta.remote_id
            cover_url = cover_url if cover_url is not None else meta.cover_url
        record = self._require_enabled(channel_id)
        cid = record.id
        rid = str(remote_id or "").strip() if remote_id is not None else ""
        if not getattr(record.manifest.capabilities, "cover", False):
            return None
        try:
            if not cover_url:
                if not rid:
                    raise ChannelError("缺少远程书籍 ID 或封面地址", "invalid_argument", cid)
                detail = self._coerce_meta(record.adapter.get_book_detail(rid), cid)
                cover_url = detail.cover_url
            if not cover_url:
                return None
            url = str(cover_url).strip()
            if not url:
                return None
            cache_path = self._cover_cache_path(url)
            if use_cache:
                try:
                    if cache_path.is_file():
                        data = cache_path.read_bytes()
                        if data:
                            self._mark_ok(record)
                            return data
                except OSError:
                    pass
            meta = OnlineBookMeta(
                channel_id=cid,
                remote_id=rid or "cover",
                title="",
                cover_url=url,
            )
            raw = record.adapter.get_cover(meta)
            if raw is None:
                return None
            if not isinstance(raw, (bytes, bytearray)):
                raise ChannelError("封面数据不是二进制内容", "invalid_response", cid)
            data = bytes(raw)
            if not data:
                return None
            if use_cache and len(data) <= 4 * 1024 * 1024:
                try:
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    temp = cache_path.with_name(cache_path.name + f".{os.getpid()}.tmp")
                    temp.write_bytes(data)
                    os.replace(temp, cache_path)
                except OSError:
                    pass
            self._mark_ok(record)
            return data
        except Exception as exc:
            self._mark_error(record, exc)
            if isinstance(exc, ChannelError):
                raise
            raise ChannelError(f"获取封面失败：{_describe(exc)}", "channel_error", cid) from exc

    fetch_cover = get_cover
    get_cover_bytes = get_cover

    # ------------------------------------------------------------- lifecycle
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            records = list(self._records.values())
            self._search_cache.clear()
        for record in records:
            try:
                close = getattr(record.adapter, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass

    def __enter__(self) -> "ChannelManager":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


__all__ = [
    "ChannelManager",
    "ChannelRecord",
    "ChannelManifest",
    "ChannelCapabilities",
    "ChannelHealth",
    "ChannelError",
    "STATE_FILENAME",
]
