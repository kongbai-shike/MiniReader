"""Secure installation of independently distributed MiniReader modules.

Modules are unpacked into ``<modules_dir>/<id>/``.  Installation requires an
SHA-256 digest, rejects archive path escapes and non-regular members, and
replaces an existing version only after a complete validation.  Uninstall
removes only the module directory; its user data in ``plugin_data/<id>`` is
kept unless explicitly requested otherwise.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from .. import __version__ as _APP_VERSION
from ..plugins.manifest import is_compatible, is_valid_plugin_id
from ..plugins.storage import plugin_data_dir
from .manifest import (
    DEFAULT_MODULES_INDEX_URL,
    PROTOCOL_VERSION,
    ModuleIndex,
    ModuleIndexEntry,
    ModuleManifest,
    ModuleManifestError,
    load_module_manifest,
    parse_module_index,
)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
MAX_ZIP_ENTRIES = 20000
MAX_INDEX_BYTES = 2 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_CHUNK = 64 * 1024


class ModuleInstallError(RuntimeError):
    """Download, checksum, archive, validation or filesystem install failure."""


def _modules_root() -> Path:
    from ..app_paths import user_data_dir

    return user_data_dir() / "modules"


def _validate_url(url: str, *, allow_insecure_loopback: bool) -> None:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
    except ValueError as exc:
        raise ModuleInstallError(f"下载地址无效: {exc}") from exc
    if parsed.username is not None or parsed.password is not None:
        raise ModuleInstallError("下载地址不能包含用户名或密码")
    if parsed.scheme == "https" and host:
        return
    if (
        allow_insecure_loopback
        and parsed.scheme == "http"
        and host in _LOOPBACK_HOSTS
    ):
        return
    raise ModuleInstallError(
        "模块下载仅允许 HTTPS 地址"
        + ("（例外：已显式允许本机回环 HTTP）" if allow_insecure_loopback else "")
    )


class _CheckedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allow_insecure_loopback: bool) -> None:
        super().__init__()
        self._allow_insecure_loopback = allow_insecure_loopback

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _validate_url(newurl, allow_insecure_loopback=self._allow_insecure_loopback)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_checked(
    url: str,
    *,
    timeout: float,
    allow_insecure_loopback: bool,
) -> Any:
    if timeout <= 0:
        raise ModuleInstallError("下载超时必须大于 0 秒")
    _validate_url(url, allow_insecure_loopback=allow_insecure_loopback)
    opener = urllib.request.build_opener(
        _CheckedRedirectHandler(allow_insecure_loopback=allow_insecure_loopback)
    )
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "MiniReader-ModuleInstaller/1", "Accept": "*/*"},
    )
    try:
        return opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise ModuleInstallError(f"下载失败：HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise ModuleInstallError(f"下载失败：{exc}") from exc


def _safe_member_parts(name: str) -> tuple[str, ...]:
    if not name or "\x00" in name or "\\" in name or ":" in name:
        raise ModuleInstallError(f"压缩包包含不安全的成员名: {name!r}")
    posix = PurePosixPath(name)
    parts = tuple(part for part in posix.parts if part not in ("", "."))
    if posix.is_absolute() or name.startswith("/") or not parts:
        if name.rstrip("/") == "":
            return ()
        raise ModuleInstallError(f"压缩包包含绝对或空路径: {name!r}")
    if any(part == ".." for part in parts):
        raise ModuleInstallError(f"压缩包包含路径穿越成员: {name!r}")
    return parts


def _extract_checked(archive: zipfile.ZipFile, destination: Path) -> None:
    root = destination.resolve()
    total = 0
    entries = archive.infolist()
    if len(entries) > MAX_ZIP_ENTRIES:
        raise ModuleInstallError("压缩包成员数量超出安全上限")
    seen: set[tuple[str, ...]] = set()
    for info in entries:
        parts = _safe_member_parts(info.filename)
        if not parts:
            continue
        if parts in seen:
            raise ModuleInstallError(f"压缩包包含重复成员: {info.filename!r}")
        seen.add(parts)
        mode = (info.external_attr >> 16) & 0o170000
        if mode and mode not in (stat.S_IFREG, stat.S_IFDIR):
            raise ModuleInstallError(f"压缩包不允许符号链接或特殊文件: {info.filename!r}")
        if info.flag_bits & 0x1:
            raise ModuleInstallError("不支持加密的模块压缩包")
        target = root.joinpath(*parts)
        try:
            target.resolve().relative_to(root)
        except ValueError as exc:
            raise ModuleInstallError(f"压缩包成员越出模块目录: {info.filename!r}") from exc
        if info.is_dir() or info.filename.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
            continue
        total += info.file_size
        if info.file_size < 0 or total > MAX_EXTRACTED_BYTES:
            raise ModuleInstallError("模块解压后体积超出安全上限")
        target.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with archive.open(info, "r") as source, target.open("wb") as stream:
                while True:
                    block = source.read(_CHUNK)
                    if not block:
                        break
                    written += len(block)
                    if written > info.file_size or total - info.file_size + written > MAX_EXTRACTED_BYTES:
                        raise ModuleInstallError("模块解压数据超出声明大小或安全上限")
                    stream.write(block)
        except ModuleInstallError:
            raise
        except (OSError, RuntimeError, zipfile.BadZipFile, ValueError) as exc:
            raise ModuleInstallError(f"解压模块失败: {exc}") from exc
        if written != info.file_size:
            raise ModuleInstallError(f"压缩包成员长度不一致: {info.filename!r}")


class ModuleInstaller:
    """Download, verify, install and remove independent module directories."""

    def __init__(
        self,
        modules_dir: Path | str | None = None,
        *,
        app_version: str | None = None,
        open_timeout: float = 15.0,
        data_root: Path | str | None = None,
    ) -> None:
        self.modules_dir = Path(modules_dir) if modules_dir is not None else _modules_root()
        self.app_version = app_version or _APP_VERSION
        self.open_timeout = float(open_timeout)
        # Optional override used by an injected/isolated host. Keeping the
        # fallback lazy in uninstall preserves the original public behaviour.
        self.data_root = Path(data_root) if data_root is not None else None

    # -- release index -----------------------------------------------------
    def fetch_index(
        self,
        index_url: str = DEFAULT_MODULES_INDEX_URL,
        timeout: float = 15,
        allow_insecure_loopback: bool = False,
    ) -> ModuleIndex:
        response = _open_checked(
            index_url, timeout=timeout, allow_insecure_loopback=allow_insecure_loopback
        )
        try:
            with response:
                length = response.headers.get("Content-Length")
                if length is not None:
                    try:
                        if int(length) > MAX_INDEX_BYTES:
                            raise ModuleInstallError("模块索引体积超出安全上限")
                    except ValueError:
                        pass
                chunks: list[bytes] = []
                size = 0
                while True:
                    block = response.read(_CHUNK)
                    if not block:
                        break
                    size += len(block)
                    if size > MAX_INDEX_BYTES:
                        raise ModuleInstallError("模块索引体积超出安全上限")
                    chunks.append(block)
            try:
                return parse_module_index(b"".join(chunks))
            except ModuleManifestError as exc:
                raise ModuleInstallError(f"模块索引无效: {exc}") from exc
        except ModuleInstallError:
            raise
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise ModuleInstallError(f"读取模块索引失败: {exc}") from exc

    # -- local packages ----------------------------------------------------
    def install_from_zip(
        self, zip_path: Path | str, expected_sha256: str | None = None
    ) -> ModuleManifest:
        """Validate and atomically install one local module ZIP.

        ``expected_sha256`` is mandatory.  On failure any previously installed
        copy is restored and no partially installed directory is left behind.
        """
        if not isinstance(expected_sha256, str) or _SHA256_RE.fullmatch(expected_sha256) is None:
            raise ModuleInstallError("安装模块必须提供有效的 SHA-256 校验值")
        source = Path(zip_path)
        try:
            if not source.is_file() or source.is_symlink():
                raise ModuleInstallError(f"模块压缩包不存在或不是普通文件: {source}")
            if source.stat().st_size > MAX_ARCHIVE_BYTES:
                raise ModuleInstallError("模块压缩包体积超出安全上限")
            digest = hashlib.sha256()
            with source.open("rb") as stream:
                while True:
                    block = stream.read(_CHUNK * 8)
                    if not block:
                        break
                    digest.update(block)
        except ModuleInstallError:
            raise
        except OSError as exc:
            raise ModuleInstallError(f"读取模块压缩包失败: {exc}") from exc
        if digest.hexdigest().lower() != expected_sha256.lower():
            raise ModuleInstallError("模块 SHA-256 校验失败，已拒绝安装")

        parent = self.modules_dir
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ModuleInstallError(f"无法创建模块目录: {exc}") from exc
        workspace = Path(tempfile.mkdtemp(prefix=".module-install-", dir=parent))
        backup: Path | None = None
        target: Path | None = None
        moved = False
        try:
            extract_root = workspace / "extract"
            extract_root.mkdir()
            try:
                archive = zipfile.ZipFile(source, "r")
            except (OSError, zipfile.BadZipFile) as exc:
                raise ModuleInstallError(f"模块不是有效的 ZIP 压缩包: {exc}") from exc
            with archive:
                _extract_checked(archive, extract_root)

            module_root = extract_root
            if not (module_root / "module.json").is_file():
                children = list(extract_root.iterdir())
                dirs = [p for p in children if p.is_dir() and not p.is_symlink()]
                files = [p for p in children if not p.is_dir() or p.is_symlink()]
                if len(dirs) == 1 and not files and (dirs[0] / "module.json").is_file():
                    module_root = dirs[0]
                else:
                    raise ModuleInstallError("模块压缩包根目录缺少 module.json")
            try:
                manifest = load_module_manifest(module_root)
            except ModuleManifestError as exc:
                raise ModuleInstallError(f"模块清单无效: {exc}") from exc
            if not is_compatible(manifest.min_app_version, self.app_version):
                raise ModuleInstallError(
                    f"模块需要 MiniReader ≥ {manifest.min_app_version}，当前为 {self.app_version}"
                )
            entry_file = module_root / manifest.entry
            try:
                entry_file.resolve().relative_to(module_root.resolve())
            except ValueError as exc:
                raise ModuleInstallError("模块入口文件越出模块目录") from exc
            if not entry_file.is_file() or entry_file.is_symlink():
                raise ModuleInstallError(f"模块入口文件不存在: {manifest.entry}")

            target = parent / manifest.id
            if target.is_symlink():
                raise ModuleInstallError("既有模块目录是符号链接，已拒绝替换")
            if target.exists():
                backup = parent / (
                    f".backup-{manifest.id}-{os.getpid()}-{time.monotonic_ns()}"
                )
                try:
                    os.replace(target, backup)
                except OSError as exc:
                    raise ModuleInstallError(f"无法备份旧版本，已取消升级: {exc}") from exc
            try:
                os.replace(module_root, target)
                moved = True
            except OSError as exc:
                if backup is not None and backup.exists() and not target.exists():
                    try:
                        os.replace(backup, target)
                        backup = None
                    except OSError:
                        pass
                raise ModuleInstallError(f"写入新版本失败，已保留旧版本: {exc}") from exc
            if backup is not None:
                try:
                    shutil.rmtree(backup)
                except OSError:
                    pass
                backup = None
            return manifest
        except ModuleInstallError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise ModuleInstallError(f"安装模块失败: {exc}") from exc
        finally:
            if not moved and backup is not None and backup.exists():
                if target is not None and not target.exists():
                    try:
                        os.replace(backup, target)
                    except OSError:
                        pass
            shutil.rmtree(workspace, ignore_errors=True)

    def download_and_install(
        self,
        entry: ModuleIndexEntry,
        progress_cb: Callable[[int, int], Any] | None = None,
        timeout: float = 60,
        allow_insecure_loopback: bool = False,
    ) -> ModuleManifest:
        if not isinstance(entry, ModuleIndexEntry):
            raise ModuleInstallError("下载安装需要模块索引项（ModuleIndexEntry）")
        if entry.protocol_version != PROTOCOL_VERSION:
            raise ModuleInstallError(f"不支持的模块协议版本: {entry.protocol_version}")
        if not is_compatible(entry.min_app_version, self.app_version):
            raise ModuleInstallError(
                f"模块需要 MiniReader ≥ {entry.min_app_version}，当前为 {self.app_version}"
            )
        if entry.size_bytes > MAX_DOWNLOAD_BYTES:
            raise ModuleInstallError("模块下载体积超出安全上限")
        response = _open_checked(
            entry.download_url,
            timeout=timeout,
            allow_insecure_loopback=allow_insecure_loopback,
        )
        temp_root = Path(tempfile.mkdtemp(prefix="minireader-module-download-"))
        archive_path = temp_root / f"{entry.id}.zip"
        try:
            with response:
                length = response.headers.get("Content-Length")
                if length is not None:
                    try:
                        announced = int(length)
                    except ValueError:
                        announced = -1
                    if announced > MAX_DOWNLOAD_BYTES or announced > entry.size_bytes:
                        raise ModuleInstallError("模块下载体积与索引声明不符")
                digest = hashlib.sha256()
                downloaded = 0
                with archive_path.open("wb") as stream:
                    while True:
                        block = response.read(_CHUNK)
                        if not block:
                            break
                        downloaded += len(block)
                        if downloaded > entry.size_bytes or downloaded > MAX_DOWNLOAD_BYTES:
                            raise ModuleInstallError("模块下载体积超出索引声明或安全上限")
                        digest.update(block)
                        stream.write(block)
                        if progress_cb is not None:
                            progress_cb(downloaded, entry.size_bytes)
            if downloaded != entry.size_bytes:
                raise ModuleInstallError(
                    f"模块下载体积不符（期望 {entry.size_bytes}，实际 {downloaded}）"
                )
            if digest.hexdigest().lower() != entry.sha256:
                raise ModuleInstallError("模块 SHA-256 校验失败，已拒绝安装")
            return self.install_from_zip(archive_path, expected_sha256=entry.sha256)
        except ModuleInstallError:
            raise
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise ModuleInstallError(f"下载模块失败: {exc}") from exc
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)

    # -- installed state ---------------------------------------------------
    def uninstall(self, module_id: str, remove_data: bool = False) -> bool:
        if not is_valid_plugin_id(module_id):
            raise ModuleInstallError("模块 ID 不合法")
        target = self.modules_dir / module_id
        try:
            if target.is_symlink() or not target.is_dir():
                raise ModuleInstallError(f"模块 {module_id} 未安装")
            shutil.rmtree(target)
            if remove_data:
                data_dir = (
                    self.data_root / module_id
                    if self.data_root is not None
                    else plugin_data_dir(module_id)
                )
                if data_dir.is_symlink():
                    raise ModuleInstallError("模块数据目录是符号链接，已拒绝清除")
                if data_dir.exists():
                    shutil.rmtree(data_dir)
            return True
        except ModuleInstallError:
            raise
        except OSError as exc:
            raise ModuleInstallError(f"卸载模块失败: {exc}") from exc

    def list_installed(self) -> list[dict[str, Any]]:
        """Return safe per-directory status records; never raise for one module."""
        try:
            if not self.modules_dir.is_dir():
                return []
            children = sorted(self.modules_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            return []
        records: list[dict[str, Any]] = []
        for child in children:
            if child.name.startswith(".") or child.is_symlink():
                continue
            if not child.is_dir():
                continue
            record: dict[str, Any] = {
                "id": child.name,
                "path": str(child),
                "manifest": None,
                "error": "",
            }
            try:
                manifest = load_module_manifest(child)
                record["id"] = manifest.id
                record["manifest"] = manifest
                if not is_compatible(manifest.min_app_version, self.app_version):
                    record["error"] = (
                        f"需要 MiniReader ≥ {manifest.min_app_version}，当前为 {self.app_version}"
                    )
            except Exception as exc:  # one bad module must not break discovery
                record["error"] = str(exc)
            records.append(record)
        return records
