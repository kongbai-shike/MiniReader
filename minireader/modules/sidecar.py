"""No-port side-car processes speaking newline-delimited JSON-RPC 2.0.

The transport is the child's stdin/stdout (UTF-8, one JSON object per line).
Host side APIs are independent of Qt and never raise a child's crash into an
unrelated module: pending calls fail only for the affected process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .. import __version__ as _APP_VERSION
from ..plugins.manifest import is_compatible, is_valid_plugin_id
from .manifest import (
    MODULE_MANIFEST_FILE_NAME,
    PROTOCOL_VERSION,
    ModuleManifest,
    ModuleManifestError,
    load_module_manifest,
)


class SidecarError(RuntimeError):
    """Base error for side-car lifecycle and transport failures."""


class SidecarStartError(SidecarError):
    """The child process could not be started."""


class SidecarTimeoutError(SidecarError, TimeoutError):
    """A request, handshake or shutdown exceeded its timeout."""


class SidecarCrashedError(SidecarError):
    """The child's stdout closed / process exited before answering."""


class SidecarProtocolError(SidecarError):
    """Handshake or JSON-RPC protocol requirements were not met."""


class JsonRpcError(SidecarError):
    """An error response returned by the remote endpoint."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: Exception | None = None


def _json_line(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class SidecarProcess:
    """One JSON-RPC child process with reader threads and timeout-bound calls."""

    def __init__(
        self,
        module_id: str,
        command: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        on_notification: Callable[[str, str, Any], None] | None = None,
        on_request: Callable[[str, str, Any], Any] | None = None,
    ) -> None:
        if not command:
            raise ValueError("command 不能为空")
        self.module_id = module_id
        self.command = [str(part) for part in command]
        self.cwd = str(cwd) if cwd is not None else None
        self._env_overrides = dict(env or {})
        self._on_notification = on_notification
        self._on_request = on_request
        self.process: subprocess.Popen[bytes] | None = None
        self._state_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, _Pending] = {}
        self._closed = False
        self._close_reason: SidecarError | None = None
        self._started = False
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lines: deque[str] = deque(maxlen=80)
        self.protocol_errors: list[str] = []
        self.ready_event = threading.Event()
        self.exit_code: int | None = None

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        with self._state_lock:
            if self._started:
                return
            self._started = True
        environment = os.environ.copy()
        environment.update(self._env_overrides)
        environment.setdefault("PYTHONUNBUFFERED", "1")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self.process = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                env=environment,
                creationflags=creationflags,
                bufsize=0,
            )
        except (OSError, ValueError) as exc:
            with self._state_lock:
                self._closed = True
                self._close_reason = SidecarCrashedError(
                    f"模块 {self.module_id} 启动失败：{exc}"
                )
            raise SidecarStartError(f"模块 {self.module_id} 启动失败：{exc}") from exc
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name=f"module-{self.module_id}-stdout", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, name=f"module-{self.module_id}-stderr", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    def is_alive(self) -> bool:
        process = self.process
        return bool(
            process is not None and process.poll() is None and not self._closed
        )

    def stderr_tail(self, limit: int = 20) -> str:
        with self._state_lock:
            lines = list(self._stderr_lines)[-max(0, int(limit)):]
        return "\n".join(lines).strip()

    # -- outgoing messages -------------------------------------------------
    def request(self, method: str, params: Any = None, timeout: float = 15.0) -> Any:
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        with self._state_lock:
            if not self._started or self._closed or self.process is None or self.process.poll() is not None:
                raise self._close_reason or SidecarCrashedError(f"模块 {self.module_id} 未运行")
            request_id = self._next_id
            self._next_id += 1
            pending = _Pending()
            self._pending[request_id] = pending
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._write(payload)
        except SidecarError as exc:
            with self._state_lock:
                self._pending.pop(request_id, None)
            if pending.error is None:
                pending.error = exc
            raise exc
        if not pending.event.wait(timeout):
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise SidecarTimeoutError(
                f"模块 {self.module_id} 的 {method} 超时（{timeout}s）"
            )
        if pending.error is not None:
            raise pending.error
        return pending.result

    def notify(self, method: str, params: Any = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._write(payload)

    def _write(self, payload: Mapping[str, Any]) -> None:
        data = _json_line(payload)
        with self._write_lock:
            process = self.process
            if (
                process is None
                or process.stdin is None
                or self._closed
                or process.poll() is not None
            ):
                raise self._close_reason or SidecarCrashedError(f"模块 {self.module_id} 未运行")
            try:
                process.stdin.write(data)
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise self._close_reason or SidecarCrashedError(
                    f"写入模块 {self.module_id} 失败：{exc}"
                ) from exc

    # -- incoming messages -------------------------------------------------
    def _read_stdout(self) -> None:
        process = self.process
        assert process is not None and process.stdout is not None
        try:
            while True:
                raw = process.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="strict").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except (ValueError, TypeError) as exc:
                    self.protocol_errors.append(f"非法 JSON: {exc}")
                    continue
                if not isinstance(message, dict):
                    self.protocol_errors.append("消息顶层不是对象")
                    continue
                self._dispatch(message)
        except (OSError, ValueError, UnicodeError) as exc:
            self.protocol_errors.append(f"读取模块输出失败: {exc}")
        finally:
            self._mark_closed()

    def _read_stderr(self) -> None:
        process = self.process
        assert process is not None and process.stderr is not None
        try:
            while True:
                raw = process.stderr.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    with self._state_lock:
                        self._stderr_lines.append(text)
        except (OSError, ValueError):
            pass

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        has_id = "id" in message and message.get("id") is not None
        if isinstance(method, str) and method:
            if has_id:
                threading.Thread(
                    target=self._answer_request,
                    args=(message["id"], method, message.get("params")),
                    name=f"module-{self.module_id}-request",
                    daemon=True,
                ).start()
            else:
                if method == "host.ready":
                    self.ready_event.set()
                callback = self._on_notification
                if callback is not None:
                    try:
                        callback(self.module_id, method, message.get("params"))
                    except Exception as exc:
                        self.protocol_errors.append(f"通知处理失败: {exc}")
            return
        if "id" not in message or ("result" not in message and "error" not in message):
            self.protocol_errors.append("未知 JSON-RPC 消息")
            return
        request_id = message.get("id")
        if not isinstance(request_id, int) or isinstance(request_id, bool):
            return
        with self._state_lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            return
        error = message.get("error")
        if error is not None:
            if isinstance(error, dict):
                pending.error = JsonRpcError(
                    error.get("code", -32000),
                    str(error.get("message", "模块返回错误")),
                    error.get("data"),
                )
            else:
                pending.error = JsonRpcError(-32000, str(error))
        else:
            pending.result = message.get("result")
        pending.event.set()

    def _answer_request(self, request_id: Any, method: str, params: Any) -> None:
        callback = self._on_request
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        try:
            if callback is None:
                raise JsonRpcError(-32601, f"不支持的方法: {method}")
            response["result"] = callback(self.module_id, method, params)
        except JsonRpcError as exc:
            response["error"] = {"code": exc.code, "message": exc.message}
            if exc.data is not None:
                response["error"]["data"] = exc.data
        except Exception as exc:
            response["error"] = {"code": -32603, "message": str(exc) or "模块回调失败"}
        try:
            self._write(response)
        except SidecarError:
            pass

    def _mark_closed(self, reason: SidecarError | None = None) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            process = self.process
            if process is not None:
                self.exit_code = process.poll()
            detail = self.stderr_tail(8)
            crash = reason or SidecarCrashedError(
                f"模块 {self.module_id} 已退出"
                + (f"（退出码 {self.exit_code}）" if self.exit_code is not None else "")
                + (f": {detail}" if detail else "")
            )
            self._close_reason = crash
            pending_values = list(self._pending.values())
            self._pending.clear()
        for pending in pending_values:
            pending.error = crash
            pending.event.set()

    # -- stopping ----------------------------------------------------------
    def wait_and_terminate(self, grace: float = 1.0) -> None:
        """Wait for self-exit, then terminate and finally kill if necessary."""
        process = self.process
        if process is None:
            return
        try:
            process.wait(timeout=max(0.0, grace))
        except subprocess.TimeoutExpired:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        with self._state_lock:
            self.exit_code = process.poll()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        self._mark_closed()
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=0.3)

    def terminate(self, grace: float = 1.0) -> None:
        self.wait_and_terminate(grace)


class SidecarHost:
    """Starts installed side-car modules and routes host callbacks to them."""

    def __init__(
        self,
        modules_dir: Path | str | None = None,
        *,
        app_version: str | None = None,
        register_entry_cb: Callable[[str, dict[str, Any]], Any] | None = None,
        open_book_cb: Callable[[str, Any], Any] | None = None,
        refresh_book_cb: Callable[[str, Any], Any] | None = None,
        show_message_cb: Callable[[str, str, str, str], Any] | None = None,
        theme_provider: Callable[[], str] | str | None = None,
    ) -> None:
        if modules_dir is None:
            from ..app_paths import user_data_dir

            modules_dir = user_data_dir() / "modules"
        self.modules_dir = Path(modules_dir)
        self.app_version = app_version or _APP_VERSION
        self.register_entry_cb = register_entry_cb
        self.open_book_cb = open_book_cb
        self.refresh_book_cb = refresh_book_cb
        self.show_message_cb = show_message_cb
        self._theme_provider = theme_provider if theme_provider is not None else "light"
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._processes: dict[str, SidecarProcess] = {}
        self._errors: dict[str, str] = {}
        self.entries: dict[str, list[dict[str, Any]]] = {}
        self.messages: list[dict[str, str]] = []
        self._theme = "light"
        self._stealth = False

    # -- host-facing state -------------------------------------------------
    def register(self, module_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Register a module-provided UI entry; also exposed for unit tests."""
        entry = {
            "entry_id": str(payload.get("entry_id", "")),
            "label": str(payload.get("label", "")),
            "tooltip": str(payload.get("tooltip", "")),
        }
        if not entry["entry_id"] or not entry["label"]:
            raise ValueError("entry_id 与 label 不能为空")
        with self._lock:
            entries = self.entries.setdefault(module_id, [])
            entries[:] = [old for old in entries if old["entry_id"] != entry["entry_id"]]
            entries.append(entry)
        callback = self.register_entry_cb
        if callback is not None:
            callback(module_id, dict(entry))
        return {"ok": True}

    def _module_request(self, module_id: str, method: str, params: Any) -> Any:
        payload = params if isinstance(params, dict) else {}
        if method == "host.ready":
            with self._lock:
                process = self._processes.get(module_id)
            if process is not None:
                process.ready_event.set()
            return {"ok": True}
        if method == "host.register_entry":
            return self.register(module_id, payload)
        if method == "host.open_book":
            callback = self.open_book_cb
            if callback is None:
                return {"ok": True, "opened": False}
            result = callback(module_id, payload.get("book", payload))
            return {"ok": True, "opened": bool(True if result is None else result)}
        if method == "host.refresh_book":
            callback = self.refresh_book_cb
            if callback is not None:
                callback(module_id, payload.get("book", payload))
            return {"ok": True}
        if method == "host.show_message":
            title = str(payload.get("title", ""))
            message = str(payload.get("message", ""))
            level = str(payload.get("level", "info"))
            with self._lock:
                self.messages.append(
                    {"module_id": module_id, "title": title, "message": message, "level": level}
                )
            callback = self.show_message_cb
            if callback is not None:
                callback(module_id, title, message, level)
            return {"ok": True}
        if method == "host.get_theme":
            provider = self._theme_provider
            theme = str(provider() if callable(provider) else provider)
            return {"theme": theme}
        raise JsonRpcError(-32601, f"不支持的宿主方法: {method}")

    def _module_notification(self, module_id: str, method: str, params: Any) -> None:
        self._module_request(module_id, method, params)

    def _failure(self, module_id: str, exc: BaseException, *, remember: bool = True) -> None:
        if remember:
            with self._lock:
                self._errors[module_id] = str(exc)

    # -- lifecycle ---------------------------------------------------------
    def _manifest_for(self, module_id: str) -> tuple[Path, ModuleManifest]:
        if not is_valid_plugin_id(module_id):
            raise SidecarError("模块 ID 不合法")
        directory = self.modules_dir / module_id
        if not directory.is_dir() or directory.is_symlink():
            raise SidecarError(f"模块 {module_id} 未安装")
        try:
            manifest = load_module_manifest(directory)
        except ModuleManifestError as exc:
            raise SidecarError(f"模块 {module_id} 清单无效：{exc}") from exc
        if manifest.id != module_id:
            raise SidecarError(f"模块目录名与清单 id 不一致：{module_id} != {manifest.id}")
        if not is_compatible(manifest.min_app_version, self.app_version):
            raise SidecarError(
                f"模块 {module_id} 需要 MiniReader ≥ {manifest.min_app_version}，"
                f"当前为 {self.app_version}"
            )
        return directory, manifest

    def _command_for(self, directory: Path, manifest: ModuleManifest) -> list[str]:
        entry = directory / manifest.entry
        try:
            resolved = entry.resolve()
            resolved.relative_to(directory.resolve())
        except (OSError, ValueError) as exc:
            raise SidecarError("模块入口文件路径不合法") from exc
        if not resolved.is_file():
            raise SidecarError(f"模块入口文件不存在：{manifest.entry}")
        args = list(manifest.host_args)
        if resolved.suffix.lower() == ".py":
            return [sys.executable, "-u", str(resolved), *args]
        return [str(resolved), *args]

    def start_module(self, module_id: str, timeout: float = 15.0) -> SidecarProcess:
        """Launch one module, perform hello handshake and wait for host.ready."""
        with self._start_lock:
            with self._lock:
                existing = self._processes.get(module_id)
                if existing is not None and existing.is_alive():
                    return existing
                self._processes.pop(module_id, None)
                if existing is not None:
                    # A crashed/replaced child's pipes and process handle are still
                    # open even though its reader thread marked it closed.  Release
                    # them before installing a fresh process for the same module.
                    existing.wait_and_terminate(grace=0.1)
            directory, manifest = self._manifest_for(module_id)
            command = self._command_for(directory, manifest)
            process = SidecarProcess(
                module_id,
                command,
                cwd=directory,
                on_notification=self._module_notification,
                on_request=self._module_request,
            )
            with self._lock:
                self._processes[module_id] = process
            try:
                process.start()
                hello = process.request(
                    "module.hello",
                    {
                        "host": "MiniReader",
                        "app_version": self.app_version,
                        "protocol_version": PROTOCOL_VERSION,
                    },
                    timeout=timeout,
                )
                if not isinstance(hello, dict):
                    raise SidecarProtocolError("module.hello 结果不是对象")
                protocol = hello.get("protocol_version")
                if protocol != PROTOCOL_VERSION or isinstance(protocol, bool):
                    raise SidecarProtocolError(
                        f"模块协议版本不兼容（期望 {PROTOCOL_VERSION}，收到 {protocol!r}）"
                    )
                if hello.get("id") not in (None, "", module_id):
                    raise SidecarProtocolError("module.hello 返回了不同的模块 id")
                if not process.ready_event.wait(timeout):
                    raise SidecarTimeoutError("等待模块发送 host.ready 超时")
                with self._lock:
                    theme = self._theme
                    stealth = self._stealth
                try:
                    process.notify("host.theme_changed", {"theme": theme})
                    process.notify("host.set_stealth", {"hidden": stealth})
                except SidecarError:
                    pass
                with self._lock:
                    self._errors.pop(module_id, None)
                return process
            except BaseException as exc:
                self._failure(module_id, exc)
                try:
                    process.terminate(grace=0.2)
                except Exception:
                    pass
                with self._lock:
                    if self._processes.get(module_id) is process:
                        self._processes.pop(module_id, None)
                if isinstance(exc, SidecarError):
                    raise
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                raise SidecarError(f"启动模块 {module_id} 失败：{exc}") from exc

    def call(
        self, module_id: str, method: str, params: Any = None, timeout: float = 15.0
    ) -> Any:
        with self._lock:
            process = self._processes.get(module_id)
        if process is None or not process.is_alive():
            process = self.start_module(module_id, timeout=timeout)
        try:
            return process.request(method, params, timeout=timeout)
        except SidecarError as exc:
            self._failure(module_id, exc)
            raise

    def notify(self, module_id: str, method: str, params: Any = None) -> None:
        with self._lock:
            process = self._processes.get(module_id)
        if process is None or not process.is_alive():
            raise SidecarError(f"模块 {module_id} 未运行")
        try:
            process.notify(method, params)
        except SidecarError as exc:
            self._failure(module_id, exc)
            raise

    def open_ui(self, module_id: str, timeout: float = 15.0) -> Any:
        return self.call(module_id, "module.open_ui", {}, timeout=timeout)

    def broadcast_stealth(self, hidden: bool) -> None:
        with self._lock:
            self._stealth = bool(hidden)
            processes = list(self._processes.items())
        for module_id, process in processes:
            if not process.is_alive():
                continue
            try:
                process.notify("host.set_stealth", {"hidden": bool(hidden)})
            except SidecarError as exc:
                self._failure(module_id, exc)

    def broadcast_theme(self, theme: str) -> None:
        value = str(theme)
        with self._lock:
            self._theme = value
            processes = list(self._processes.items())
        for module_id, process in processes:
            if not process.is_alive():
                continue
            try:
                process.notify("host.theme_changed", {"theme": value})
            except SidecarError as exc:
                self._failure(module_id, exc)

    def stop_module(self, module_id: str, timeout: float = 5.0) -> bool:
        with self._lock:
            process = self._processes.pop(module_id, None)
        if process is None:
            return False
        if process.is_alive():
            try:
                process.request("module.shutdown", {}, timeout=timeout)
            except SidecarError:
                pass
        process.wait_and_terminate(grace=min(1.0, max(0.1, float(timeout))))
        return True

    def shutdown_all(self, timeout: float = 5.0) -> None:
        with self._lock:
            ids = list(self._processes)
        for module_id in ids:
            self.stop_module(module_id, timeout=timeout)

    def active_modules(self) -> list[str]:
        with self._lock:
            return [mid for mid, proc in self._processes.items() if proc.is_alive()]

    def get_status(self, module_id: str) -> dict[str, Any]:
        with self._lock:
            process = self._processes.get(module_id)
            error = self._errors.get(module_id, "")
        return {
            "id": module_id,
            "running": bool(process is not None and process.is_alive()),
            "ready": bool(process is not None and process.ready_event.is_set()),
            "error": error,
        }

    def __enter__(self) -> "SidecarHost":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.shutdown_all()
