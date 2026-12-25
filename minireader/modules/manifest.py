"""Manifest and release-index parsing for MiniReader extension modules.

The validators here reuse the plugin core's ID/SemVer rules without importing
any UI code.  A module package is a directory containing ``module.json``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from ..plugins.manifest import is_compatible, is_valid_plugin_id

MODULE_MANIFEST_FILE_NAME = "module.json"
PROTOCOL_VERSION = 1
DEFAULT_MODULES_INDEX_URL = (
    "https://github.com/kongbai-shike/MiniReader/releases/latest/download/modules-index.json"
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_INDEX_LIMIT = 2 * 1024 * 1024


class ModuleManifestError(ValueError):
    """A module manifest or release index is missing or structurally invalid."""


def _semver(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not is_compatible(value, value):
        raise ModuleManifestError(f"{field_name} 必须是完整的语义化版本号（例如 1.0.0）")
    return value


def _text(value: object, field_name: str, *, required: bool = True) -> str:
    if not isinstance(value, str):
        raise ModuleManifestError(f"{field_name} 必须是字符串")
    if required and not value.strip():
        raise ModuleManifestError(f"{field_name} 不能为空")
    return value


def _integer(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ModuleManifestError(f"{field_name} 必须是整数")
    return value


def _string_tuple(value: object, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ModuleManifestError(f"{field_name} 必须是字符串数组")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or "\x00" in item:
            raise ModuleManifestError(f"{field_name} 的每一项必须是非空字符串")
        result.append(item)
    return tuple(result)


def _relative_entry(value: object) -> str:
    text = _text(value, "entry").strip()
    posix = PurePosixPath(text)
    if (
        "\\" in text
        or ":" in text
        or "\x00" in text
        or posix.is_absolute()
        or any(part in ("", ".", "..") for part in text.split("/"))
    ):
        raise ModuleManifestError("entry 必须是模块目录内的相对文件路径")
    return text


def _check_protocol(value: object) -> int:
    protocol = _integer(value, "protocol_version")
    if protocol != PROTOCOL_VERSION:
        raise ModuleManifestError(
            f"不支持的模块协议版本 {protocol}（当前仅支持协议 {PROTOCOL_VERSION}）"
        )
    return protocol


def _nonempty_name(value: object, field_name: str) -> str:
    text = _text(value, field_name).strip()
    if not text:
        raise ModuleManifestError(f"{field_name} 不能为空")
    return text


@dataclass(frozen=True)
class ModuleManifest:
    """Parsed, validated ``module.json`` for one side-car module."""

    id: str
    name: str
    version: str
    entry: str
    schema_version: int = 1
    min_app_version: str = "1.0.0"
    protocol_version: int = PROTOCOL_VERSION
    kind: str = "sidecar"
    standalone_args: tuple[str, ...] = ()
    host_args: tuple[str, ...] = ("--host-ipc", "stdio")
    capabilities: tuple[str, ...] = ()
    description: str = ""
    author: str = ""

    def __post_init__(self) -> None:
        if not is_valid_plugin_id(self.id):
            raise ModuleManifestError("id 只能包含字母、数字、下划线和连字符，且不能为空")
        if self.schema_version != 1:
            raise ModuleManifestError(f"不支持的清单 schema_version={self.schema_version}")
        if self.protocol_version != PROTOCOL_VERSION:
            raise ModuleManifestError(f"不支持的模块协议版本 {self.protocol_version}")
        if self.kind != "sidecar":
            raise ModuleManifestError("kind 必须为 'sidecar'")
        _nonempty_name(self.name, "name")
        _semver(self.version, "version")
        _semver(self.min_app_version, "min_app_version")
        _relative_entry(self.entry)
        object.__setattr__(self, "standalone_args", _string_tuple(self.standalone_args, "standalone_args"))
        object.__setattr__(self, "host_args", _string_tuple(self.host_args, "host_args"))
        object.__setattr__(self, "capabilities", _string_tuple(self.capabilities, "capabilities"))
        _text(self.description, "description", required=False)
        _text(self.author, "author", required=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "min_app_version": self.min_app_version,
            "protocol_version": self.protocol_version,
            "kind": self.kind,
            "entry": self.entry,
            "standalone_args": list(self.standalone_args),
            "host_args": list(self.host_args),
            "capabilities": list(self.capabilities),
            "description": self.description,
            "author": self.author,
        }


@dataclass(frozen=True)
class ModuleIndexEntry:
    """One downloadable release artefact listed in ``modules-index.json``."""

    id: str
    name: str
    version: str
    description: str
    min_app_version: str
    protocol_version: int
    download_url: str
    sha256: str
    size_bytes: int
    capabilities: tuple[str, ...] = ()
    homepage: str = ""

    def __post_init__(self) -> None:
        if not is_valid_plugin_id(self.id):
            raise ModuleManifestError("模块索引项的 id 不合法")
        _nonempty_name(self.name, "name")
        _semver(self.version, "version")
        _semver(self.min_app_version, "min_app_version")
        _check_protocol(self.protocol_version)
        _text(self.description, "description", required=False)
        url = _text(self.download_url, "download_url").strip()
        if "://" not in url or any(ch.isspace() for ch in url):
            raise ModuleManifestError("download_url 必须是绝对 HTTP(S) 地址")
        _text(self.sha256, "sha256")
        if _SHA256_RE.fullmatch(self.sha256) is None:
            raise ModuleManifestError("sha256 必须是 64 位十六进制字符串")
        object.__setattr__(self, "sha256", self.sha256.lower())
        size = _integer(self.size_bytes, "size_bytes")
        if size <= 0:
            raise ModuleManifestError("size_bytes 必须是正整数")
        object.__setattr__(self, "capabilities", _string_tuple(self.capabilities, "capabilities"))
        _text(self.homepage, "homepage", required=False)


@dataclass(frozen=True)
class ModuleIndex:
    schema_version: int
    modules: tuple[ModuleIndexEntry, ...]
    updated_at: str = ""

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ModuleManifestError(f"不支持的索引 schema_version={self.schema_version}")
        _text(self.updated_at, "updated_at", required=False)
        seen: set[str] = set()
        for entry in self.modules:
            if not isinstance(entry, ModuleIndexEntry):
                raise ModuleManifestError("modules 数组的每一项都必须是模块索引项")
            if entry.id in seen:
                raise ModuleManifestError(f"模块索引中存在重复 id: {entry.id}")
            seen.add(entry.id)

    def get(self, module_id: str) -> ModuleIndexEntry | None:
        for entry in self.modules:
            if entry.id == module_id:
                return entry
        return None


def _reject_constant(token: str) -> None:
    raise ModuleManifestError(f"JSON 中不允许非有限数值 {token}")


def _read_json_object(path: Path, what: str) -> dict[str, Any]:
    try:
        if path.stat().st_size > _INDEX_LIMIT:
            raise ModuleManifestError(f"{what} 文件过大")
        raw = path.read_text(encoding="utf-8-sig")
    except ModuleManifestError:
        raise
    except (OSError, UnicodeError) as exc:
        raise ModuleManifestError(f"无法读取{what} {path.name}: {exc}") from exc
    try:
        data = json.loads(raw, parse_constant=_reject_constant)
    except ModuleManifestError:
        raise
    except (ValueError, TypeError) as exc:
        raise ModuleManifestError(f"{what} 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ModuleManifestError(f"{what} 顶层必须是 JSON 对象")
    return data


def load_module_manifest(module_dir: Path | str) -> ModuleManifest:
    """Read and validate ``<module_dir>/module.json``.

    Raises :class:`ModuleManifestError` for a missing file, malformed JSON,
    unknown schema/protocol or invalid field values.
    """
    directory = Path(module_dir)
    path = directory / MODULE_MANIFEST_FILE_NAME
    if not path.is_file():
        raise ModuleManifestError(f"模块清单缺失: {path}")
    data = _read_json_object(path, "模块清单")
    required = (
        "schema_version", "id", "name", "version", "min_app_version",
        "protocol_version", "kind", "entry",
    )
    missing = [name for name in required if name not in data]
    if missing:
        raise ModuleManifestError("模块清单缺少必填字段: " + ", ".join(missing))
    if isinstance(data.get("capabilities", []), (str, bytes, dict)):
        raise ModuleManifestError("capabilities 必须是字符串数组")
    return ModuleManifest(
        id=data["id"],
        name=data["name"],
        version=data["version"],
        entry=data["entry"],
        schema_version=_integer(data["schema_version"], "schema_version"),
        min_app_version=data["min_app_version"],
        protocol_version=_check_protocol(data["protocol_version"]),
        kind=_text(data["kind"], "kind"),
        standalone_args=_string_tuple(data.get("standalone_args", []), "standalone_args"),
        host_args=_string_tuple(data.get("host_args", ["--host-ipc", "stdio"]), "host_args"),
        capabilities=_string_tuple(data.get("capabilities", []), "capabilities"),
        description=_text(data.get("description", ""), "description", required=False),
        author=_text(data.get("author", ""), "author", required=False),
    )


def parse_module_index(source: bytes | str | Mapping[str, Any]) -> ModuleIndex:
    """Parse release index bytes/string or a parsed mapping."""
    if isinstance(source, Mapping):
        data: Any = source
    else:
        if isinstance(source, bytes):
            try:
                text = source.decode("utf-8-sig")
            except UnicodeError as exc:
                raise ModuleManifestError(f"模块索引不是 UTF-8: {exc}") from exc
        elif isinstance(source, str):
            text = source
        else:
            raise ModuleManifestError("模块索引必须是 JSON 文本或对象")
        if len(text.encode("utf-8")) > _INDEX_LIMIT:
            raise ModuleManifestError("模块索引过大")
        try:
            data = json.loads(text, parse_constant=_reject_constant)
        except ModuleManifestError:
            raise
        except (ValueError, TypeError) as exc:
            raise ModuleManifestError(f"模块索引不是合法 JSON: {exc}") from exc
    if not isinstance(data, Mapping):
        raise ModuleManifestError("模块索引顶层必须是 JSON 对象")
    for key in ("schema_version", "modules"):
        if key not in data:
            raise ModuleManifestError(f"模块索引缺少必填字段: {key}")
    raw_modules = data["modules"]
    if not isinstance(raw_modules, list):
        raise ModuleManifestError("modules 必须是数组")
    entries: list[ModuleIndexEntry] = []
    for index, raw in enumerate(raw_modules):
        if not isinstance(raw, Mapping):
            raise ModuleManifestError(f"modules[{index}] 必须是对象")
        for key in (
            "id", "name", "version", "description", "min_app_version",
            "protocol_version", "download_url", "sha256", "size_bytes",
        ):
            if key not in raw:
                raise ModuleManifestError(f"modules[{index}] 缺少必填字段: {key}")
        entries.append(
            ModuleIndexEntry(
                id=raw["id"],
                name=raw["name"],
                version=raw["version"],
                description=_text(raw["description"], "description", required=False),
                min_app_version=raw["min_app_version"],
                protocol_version=_check_protocol(raw["protocol_version"]),
                download_url=raw["download_url"],
                sha256=raw["sha256"],
                size_bytes=_integer(raw["size_bytes"], "size_bytes"),
                capabilities=_string_tuple(raw.get("capabilities", []), "capabilities"),
                homepage=_text(raw.get("homepage", ""), "homepage", required=False),
            )
        )
    return ModuleIndex(
        schema_version=_integer(data["schema_version"], "schema_version"),
        modules=tuple(entries),
        updated_at=_text(data.get("updated_at", ""), "updated_at", required=False),
    )
