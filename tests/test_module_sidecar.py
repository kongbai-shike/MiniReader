"""Structured JSON-RPC side-car process tests; no real installation or network."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from minireader.modules.manifest import ModuleManifestError
from minireader.modules.sidecar import (
    JsonRpcError,
    SidecarError,
    SidecarHost,
    SidecarProcess,
    SidecarProtocolError,
    SidecarTimeoutError,
)

_CHILD = r'''
import json
import os
import sys
import time

seen = []
next_id = 0


def send(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def read_message():
    line = sys.stdin.readline()
    if not line:
        return None
    return json.loads(line)


def rpc(method, params):
    global next_id
    next_id += 1
    request_id = "module-" + str(next_id)
    send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    while True:
        message = read_message()
        if message is None:
            raise SystemExit(0)
        if message.get("id") == request_id and ("result" in message or "error" in message):
            return message
        handle(message)


def handle(message):
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    if method in ("host.theme_changed", "host.set_stealth"):
        seen.append({"method": method, "params": params})
        return False
    if method == "module.hello":
        mode = os.environ.get("MODULE_HELLO_MODE", "ok")
        if mode == "bad_protocol":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"protocol_version": 99}})
        elif mode == "bad_type":
            send({"jsonrpc": "2.0", "id": request_id, "result": "bad"})
        elif mode == "silent":
            pass
        else:
            send({"jsonrpc": "2.0", "id": request_id, "result": {
                "protocol_version": 1, "id": os.path.basename(os.getcwd()),
                "name": "Demo Sidecar"}})
            send({"jsonrpc": "2.0", "method": "host.ready"})
        return True
    if method == "module.echo":
        send({"jsonrpc": "2.0", "id": request_id, "result": params})
    elif method == "module.get_seen":
        send({"jsonrpc": "2.0", "id": request_id, "result": seen})
    elif method == "module.open_ui":
        opened = rpc("host.open_book", {"book": {"id": "book-1", "path": "C:/book.txt"}})
        registered = rpc("host.register_entry", {"entry_id": "side-entry", "label": "Side entry", "tooltip": "tip"})
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "opened": opened.get("result"), "registered": registered.get("result")}})
    elif method == "module.trigger_host":
        refreshed = rpc("host.refresh_book", {"book": {"id": "book-2"}})
        send({"jsonrpc": "2.0", "id": request_id, "result": refreshed.get("result")})
    elif method == "module.notify":
        send({"jsonrpc": "2.0", "method": "host.show_message", "params": {
            "title": "Sidecar", "message": "hello host", "level": "warning"}})
        send({"jsonrpc": "2.0", "id": request_id, "result": "notified"})
    elif method == "module.error":
        send({"jsonrpc": "2.0", "id": request_id, "error": {
            "code": -32001, "message": "模块错误", "data": {"detail": 7}}})
    elif method == "module.wait":
        time.sleep(float(params["seconds"]))
        send({"jsonrpc": "2.0", "id": request_id, "result": "late"})
    elif method == "module.stderr":
        print("module-stderr-marker", file=sys.stderr, flush=True)
        send({"jsonrpc": "2.0", "id": request_id, "result": "logged"})
    elif method == "module.crash":
        print("crash-marker", file=sys.stderr, flush=True)
        os._exit(7)
    elif method == "module.shutdown":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"ok": True}})
    elif request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "unknown"}})
    return False


while True:
    incoming = read_message()
    if incoming is None:
        break
    handle(incoming)
'''


def _write_module(modules_dir: Path, module_id: str = "demo-module", *, app_version: str = "1.0.0") -> Path:
    directory = modules_dir / module_id
    directory.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "id": module_id,
        "name": "Demo Sidecar",
        "version": "1.0.0",
        "min_app_version": app_version,
        "protocol_version": 1,
        "kind": "sidecar",
        "entry": "sidecar.py",
    }
    (directory / "module.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "sidecar.py").write_text(_CHILD, encoding="utf-8")
    return directory


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class TestSidecar(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mr-sidecar-")
        self.root = Path(self._tmp.name)
        self._hosts = []

    def tearDown(self) -> None:
        for host in reversed(self._hosts):
            try:
                host.shutdown_all()
            except Exception:
                pass
        self._tmp.cleanup()

    def _host(self, modules, **kwargs):
        host = SidecarHost(modules, **kwargs)
        self._hosts.append(host)
        return host

    def test_start_handshake_echo_callback_notifications_and_stop(self) -> None:
        modules = self.root / "modules"
        _write_module(modules)
        opened, refreshed, shown, registered = [], [], [], []

        def register_cb(module_id, entry):
            registered.append((module_id, dict(entry)))
            return True

        def open_cb(module_id, book):
            opened.append((module_id, dict(book)))
            return True

        def refresh_cb(module_id, book):
            refreshed.append((module_id, dict(book)))

        def show_cb(module_id, title, message, level):
            shown.append((module_id, title, message, level))

        host = self._host(
            modules, app_version="1.0.0", register_entry_cb=register_cb,
            open_book_cb=open_cb, refresh_book_cb=refresh_cb, show_message_cb=show_cb,
            theme_provider=lambda: "sepia",
        )
        host.broadcast_theme("sepia")
        process = host.start_module("demo-module", timeout=5)
        self.assertIsInstance(process, SidecarProcess)
        self.assertTrue(process.is_alive())
        self.assertTrue(host.get_status("demo-module")["running"])
        self.assertTrue(host.get_status("demo-module")["ready"])
        self.assertEqual(host.active_modules(), ["demo-module"])
        self.assertEqual(host.call("demo-module", "module.echo", {"n": 3, "text": "中文"}), {"n": 3, "text": "中文"})

        # 初始主题/隐身状态由宿主握手后下发。
        self.assertTrue(_wait_until(lambda: len(host.call("demo-module", "module.get_seen")) >= 2))
        self.assertEqual(
            host.call("demo-module", "module.get_seen"),
            [{"method": "host.theme_changed", "params": {"theme": "sepia"}},
             {"method": "host.set_stealth", "params": {"hidden": False}}],
        )
        host.broadcast_theme("dark")
        host.broadcast_stealth(True)
        self.assertTrue(
            _wait_until(
                lambda: [
                    item for item in host.call("demo-module", "module.get_seen")
                    if item["method"] == "host.theme_changed" and item["params"]["theme"] == "dark"
                ]
            )
        )
        seen = host.call("demo-module", "module.get_seen")
        self.assertIn({"method": "host.set_stealth", "params": {"hidden": True}}, seen)

        self.assertEqual(
            host.call("demo-module", "module.open_ui"),
            {"opened": {"ok": True, "opened": True}, "registered": {"ok": True}},
        )
        self.assertEqual(opened, [("demo-module", {"id": "book-1", "path": "C:/book.txt"})])
        self.assertEqual(registered[0][0], "demo-module")
        self.assertEqual(registered[0][1]["entry_id"], "side-entry")
        self.assertEqual(host.entries["demo-module"][0]["tooltip"], "tip")
        self.assertEqual(host.call("demo-module", "module.trigger_host"), {"ok": True})
        self.assertEqual(refreshed, [("demo-module", {"id": "book-2"})])

        self.assertEqual(host.call("demo-module", "module.notify"), "notified")
        self.assertTrue(_wait_until(lambda: host.messages))
        self.assertEqual(
            host.messages[-1],
            {"module_id": "demo-module", "title": "Sidecar", "message": "hello host", "level": "warning"},
        )
        self.assertEqual(shown, [("demo-module", "Sidecar", "hello host", "warning")])
        self.assertEqual(host.call("demo-module", "module.stderr"), "logged")
        self.assertTrue(_wait_until(lambda: "module-stderr-marker" in process.stderr_tail()))
        self.assertIsInstance(process.protocol_errors, list)

        self.assertTrue(host.stop_module("demo-module", timeout=2))
        self.assertFalse(process.is_alive())
        self.assertEqual(host.active_modules(), [])
        self.assertFalse(host.stop_module("demo-module"))

    def test_json_rpc_error_and_timeout_do_not_kill_child(self) -> None:
        modules = self.root / "modules"
        _write_module(modules)
        host = self._host(modules, app_version="1.0.0")
        with self.assertRaises(JsonRpcError) as ctx:
            host.call("demo-module", "module.error")
        self.assertEqual(ctx.exception.code, -32001)
        self.assertIn("模块错误", str(ctx.exception))
        self.assertEqual(ctx.exception.data, {"detail": 7})
        with self.assertRaises(SidecarTimeoutError):
            host.call("demo-module", "module.wait", {"seconds": 0.35}, timeout=0.05)
        # 迟到响应被丢弃，连接仍可继续用；超时会被记入宿主状态。
        self.assertEqual(host.call("demo-module", "module.echo", [1, 2]), [1, 2])
        self.assertIn("超时", host.get_status("demo-module")["error"])
        self.assertEqual(host.active_modules(), ["demo-module"])

    def test_crash_is_reported_and_isolated_other_modules_keep_running(self) -> None:
        modules = self.root / "modules"
        _write_module(modules, "alpha")
        _write_module(modules, "beta")
        host = self._host(modules, app_version="1.0.0")
        alpha = host.start_module("alpha")
        host.start_module("beta")
        self.assertEqual(host.call("beta", "module.echo", "still-here"), "still-here")
        with self.assertRaises(SidecarError) as ctx:
            host.call("alpha", "module.crash", timeout=3)
        self.assertIn("已退出", str(ctx.exception))
        self.assertFalse(alpha.is_alive())
        self.assertFalse(host.get_status("alpha")["running"])
        self.assertTrue(host.get_status("alpha")["error"])
        # 隔离：beta 不受 alpha 崩溃影响。
        self.assertEqual(host.call("beta", "module.echo", "ok"), "ok")
        self.assertEqual(host.active_modules(), ["beta"])
        # 下次调用自动重启 alpha，清空旧错误。
        self.assertEqual(host.call("alpha", "module.echo", "fresh", timeout=5), "fresh")
        self.assertEqual(host.get_status("alpha")["error"], "")

    def test_handshake_protocol_mismatch_type_and_silent_timeout(self) -> None:
        modules = self.root / "modules"
        for module_id, mode, expected in (
            ("bad-proto", "bad_protocol", SidecarProtocolError),
            ("bad-type", "bad_type", SidecarProtocolError),
            ("silent", "silent", SidecarTimeoutError),
        ):
            with self.subTest(module_id=module_id):
                directory = _write_module(modules, module_id)
                host = self._host(modules, app_version="1.0.0")
                # hello mode 用条目目录上的环境变量不易透传，因此直接改脚本常量。
                script = directory / "sidecar.py"
                script.write_text(
                    script.read_text(encoding="utf-8").replace(
                        'os.environ.get("MODULE_HELLO_MODE", "ok")', repr(mode)
                    ),
                    encoding="utf-8",
                )
                with self.assertRaises(expected):
                    host.start_module(module_id, timeout=0.35 if mode == "silent" else 3)
                self.assertFalse(host.get_status(module_id)["running"])
                self.assertTrue(host.get_status(module_id)["error"])

    def test_missing_manifest_incompatible_version_and_invalid_id(self) -> None:
        modules = self.root / "modules"
        _write_module(modules, "too-new", app_version="99.0.0")
        host = SidecarHost(modules, app_version="1.0.0")
        with self.assertRaisesRegex(SidecarError, "未安装"):
            host.call("absent", "echo")
        with self.assertRaisesRegex(SidecarError, "需要 MiniReader"):
            host.start_module("too-new")
        with self.assertRaisesRegex(SidecarError, "ID 不合法"):
            host.start_module("../escape")
        (modules / "too-new" / "module.json").write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(SidecarError, "清单无效"):
            host.start_module("too-new")

    def test_process_rejects_bad_arguments_and_honors_isolation(self) -> None:
        with self.assertRaises(ValueError):
            SidecarProcess("x", [])
        process = SidecarProcess("orphan", ["unused"])
        self.assertFalse(process.is_alive())
        with self.assertRaises(SidecarError):
            process.request("echo")
        with self.assertRaises(ValueError):
            SidecarProcess("x", ["unused"]).request("echo", timeout=0)

    def test_direct_process_protocol_error_does_not_hide_timeout_or_notifications(self) -> None:
        notifications = []
        proc = SidecarProcess(
            "raw", [sys.executable, "-u", "-c", "import sys; sys.stdin.readline(); print('not-json', flush=True); sys.stdin.readline()"],
            on_notification=lambda *args: notifications.append(args),
        )
        self.addCleanup(proc.wait_and_terminate)
        proc.start()
        with self.assertRaises(SidecarTimeoutError):
            proc.request("hello", timeout=0.25)
        self.assertTrue(_wait_until(lambda: proc.protocol_errors, timeout=3))
        self.assertIn("非法 JSON", proc.protocol_errors[0])


if __name__ == "__main__":
    unittest.main()
