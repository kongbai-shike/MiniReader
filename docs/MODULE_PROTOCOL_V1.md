# MiniReader 独立模块协议 v1

这份文档说明 MiniReader 1.0.1 起的独立模块（side-car）格式。独立模块是**普通独立进程**，不是宿主 Qt 进程内的 Python 插件；进程崩溃、导入失败或返回畸形 JSON-RPC 都不会带崩阅读器主进程。

核心实现位于 `minireader/modules/`，只使用 Python 标准库，**不得导入 Qt、`minireader.qt` 或 `minireader.ui`**：

| 模块 | 职责 |
| --- | --- |
| `manifest.py` | 严格解析 `module.json`、发布索引 `modules-index.json`、版本兼容判断 |
| `installer.py` | HTTPS 索引/下载、SHA-256 与大小校验、安全解压、替换回滚、卸载 |
| `sidecar.py` | JSON-RPC 子进程、握手、超时、stderr 尾行、宿主回调、隔离与清理 |

本地书架（`minireader/ui/local_bookshelf_dialog.py`、托盘入口）是阅读器自带的纯本地功能，不依赖独立模块运行。

## 1. 模块目录和清单

安装后的模块放在 `user_data_dir()/modules/<id>/`，目录名必须与清单 `id` 一致。清单文件为根目录下的 `module.json`：

```json
{
  "schema_version": 1,
  "id": "reading-stats",
  "name": "阅读统计",
  "version": "1.2.0",
  "min_app_version": "1.0.0",
  "protocol_version": 1,
  "kind": "sidecar",
  "entry": "sidecar.py",
  "host_args": ["--host-ipc", "stdio"],
  "standalone_args": [],
  "capabilities": ["shelf.summary"],
  "description": "在自己的独立进程里统计本地书架。",
  "author": "Example"
}
```

必填字段：`schema_version`（当前只能为 1）、`id`、`name`、`version`、`min_app_version`、`protocol_version`（当前只能为 1）、`kind`（当前只能为 `sidecar`）、`entry`。

- `id` 仅允许 `[A-Za-z0-9._-]`，用于安装目录、索引和进程标识；禁止路径分隔符与 `..`。
- `entry` 必须是模块目录内的相对路径，不允许绝对路径、盘符、反斜杠或 `..`；入口文件必须存在。
- `host_args` 默认 `["--host-ipc", "stdio"]`；`standalone_args` 默认 `[]`。
- `capabilities` 默认 `[]`，必须为字符串数组；未知能力名保留，由具体调用方决定是否支持。
- `description`、`author` 可省略；缺失、非法 JSON、Unicode 解码失败、NaN/Infinity、字段类型错误都会抛出 `ModuleManifestError`。
- Python `.py` 入口由宿主用当前解释器加 `-u` 启动，其他入口按可执行文件直接启动。宿主永不 `exec`、`eval` 清单或加载模块代码到自身进程。

版本兼容规则：语义化版本 `主.次.修订`（可带 `-预发布`/`+构建` 后缀）；`min_app_version <= 当前应用版本` 才可启动。`is_compatible` 不比较协议版本，协议版本必须等于 1。

## 2. 发布索引与安装

索引格式（`modules-index.json`）：

```json
{
  "schema_version": 1,
  "updated_at": "2026-12-25T00:00:00Z",
  "modules": [
    {
      "id": "reading-stats",
      "name": "阅读统计",
      "version": "1.2.0",
      "description": "在自己的独立进程里统计本地书架。",
      "min_app_version": "1.0.0",
      "protocol_version": 1,
      "download_url": "https://example.com/modules/reading-stats-1.2.0.zip",
      "sha256": "64位十六进制小写或大写 SHA-256",
      "size_bytes": 12345,
      "capabilities": ["shelf.summary"],
      "homepage": "https://example.com/reading-stats"
    }
  ]
}
```

`ModuleInstaller` API：

- `fetch_index(index_url=..., timeout=15, allow_insecure_loopback=False) -> ModuleIndex`：仅 HTTPS；HTTPS 永远校验证书，不允许关闭。明文 HTTP 仅当调用方显式 `allow_insecure_loopback=True` 且主机是回环地址才可用（本机测试用）。索引上限 2 MiB。
- `download_and_install(entry, progress_cb=None, timeout=15, *, allow_insecure_loopback=False) -> ModuleManifest`：流式下载到临时文件，校验索引声明的精确大小（同时受 HTTP Content-Length 约束）和 SHA-256，再按本地安装流程处理。
- `install_from_zip(zip_path, expected_sha256) -> ModuleManifest`：`expected_sha256` 必须非空且为合法 64 位十六进制；大小写不敏感。未提供/不匹配直接拒绝安装。
- `list_installed() -> list[dict]`：每项包含 `id`、`path`、`manifest`（合法时为 `ModuleManifest`，否则 `None`）与 `error`（正常为空字符串）。单个坏目录不阻断其他模块。
- `uninstall(id, remove_data=False) -> bool`：仅移除已安装模块目录；`remove_data=False` 默认保留 `plugin_data_dir(id)` 的用户数据，只有显式传 `True` 才删除该模块数据目录。

安全边界：

1. ZIP 总大小、解压总大小、成员数量和路径深度受限；缺根清单、缺入口、清单无效或应用版本不兼容都拒绝。
2. 拒绝 `..`、绝对路径、盘符、反斜杠、NUL、重复成员、符号链接/设备文件、加密成员和截断/异常归档。
3. 升级先在同父目录解压、校验，再替换旧目录；中途失败会归位旧版本，不留下半安装树或备份残留。
4. 安装、启动时都检查入口 `resolve()` 后仍在模块目录内，拒绝目录链接越界。

## 3. 宿主启动与 JSON-RPC v1

`SidecarHost(modules_dir, app_version=..., register_entry_cb=..., open_book_cb=..., refresh_book_cb=..., show_message_cb=..., theme_provider=...)` 管理多个模块。未传目录时使用 `user_data_dir()/modules`。

启动顺序：

1. 读取并验证清单、版本与入口；同一时间每个 `id` 最多一个活动进程。
2. 以模块目录为 `cwd` 启动子进程，标准输入/标准输出交换 JSON Lines（UTF-8，每行一个 JSON 对象），标准错误单独收集尾行供诊断。
3. 宿主发请求 `module.hello`，参数 `{host: "MiniReader", app_version, protocol_version: 1}`。模块返回对象 `{protocol_version: 1, id: <目录名>, ...}`；缺失、非对象、协议不等于 1 或 id 不一致都判失败并终止子进程。
4. 模块发送通知 `host.ready`（无 id 的 `method` 消息）。宿主等待 `ready_event`，超时视为启动失败并终止进程。
5. 宿主补发当前主题 `host.theme_changed` 与隐身状态 `host.set_stealth` 通知（默认 `light` / `hidden: false`；调用过 `broadcast_theme` / `broadcast_stealth` 则为新值）。

JSON-RPC 消息：

- 请求 `{jsonrpc:"2.0", id:<整数>, method, params?}`；响应 `{jsonrpc:"2.0", id, result}` 或 `{jsonrpc:"2.0", id, error:{code,message,data?}}`。
- 通知没有 `id`。宿主/模块都应容忍未知通知；未知方法请求返回错误。
- 宿主 API：`start_module(id, timeout=15)`、`call(id, method, params, timeout=15)`（未运行/已崩溃时自动重新启动）、`notify(id, method, params)`、`open_ui(id, timeout=15)`、`stop_module(id, timeout=5)`、`shutdown_all(timeout=5)`、`active_modules()`、`get_status(id)`、`broadcast_theme(theme)`、`broadcast_stealth(hidden)`。
- `get_status(id)` 返回 `{"id", "running", "ready", "error"}`；启动、超时、崩溃或 RPC 错误会记录到 `error`，成功启动清除旧错误。
- 单次调用超时抛 `SidecarTimeoutError`，不终止仍然存活的模块；迟到响应被丢弃。模块退出/崩溃抛 `SidecarCrashedError`（含退出码和 stderr 尾行），畸形 JSON 记录到进程的 `protocol_errors` 而不抛出未捕获异常。显式 RPC `error` 抛 `JsonRpcError(code, message, data)`。
- 宿主向模块提供的回调服务（模块发请求，宿主在独立线程回复）：

| 模块调用 | 参数 | 宿主行为与结果 |
| --- | --- | --- |
| `host.open_book` | `{book: {...}}` | 调用 `open_book_cb(module_id, book)`；有回调时返回 `{ok:true, opened:<bool>}`，无回调返回 `{ok:true, opened:false}` |
| `host.refresh_book` | `{book: {...}}` | 调用 `refresh_book_cb(module_id, book)`；返回 `{ok:true}` |
| `host.register_entry` | `{entry_id, label, tooltip?}` | 记录/替换该模块同 `entry_id` 的条目并调用 `register_entry_cb(module_id, entry)`；返回 `{ok:true}`；空 `entry_id`/`label` 返回 RPC 错误 |
| `host.show_message` | `{title, message, level?}` | 记录到 `host.messages` 并调用 `show_message_cb(module_id, title, message, level)`；返回 `{ok:true}` |
| `host.get_theme` | `{}` | 返回 `{theme: <theme_provider 当前值>}` |

模块可向宿主发送通知 `host.ready`、`host.theme_changed` (`{theme}`)、`host.set_stealth` (`{hidden}`)。宿主也开始向模块发送后两者用于状态同步。

## 4. 生命周期、异常隔离与卸载

- 停止模块先请求 `module.shutdown`（超时/失败不阻塞），随后等待宽限期、terminate、必要时 kill，并关闭管道和回收线程。宿主对象支持 `with`，退出时 `shutdown_all`。
- 子进程崩溃或握手失败只影响该模块；宿主不会杀掉其他模块，不清空其他模块条目。崩溃后的下一次 `call` 可以重启该模块（新的进程状态，旧错误被清除）。
- `SidecarHost` 不直接信任模块清单或 stdout：非法消息被记录或丢弃；回调处理异常写入 `protocol_errors` 或返回 RPC error，不穿透到宿主主线程。
- 卸载只针对 `user_data_dir()/modules` 内的安装目录，默认保留 `plugin_data_dir(<id>)`。宿主关闭/卸载时调用方应取消该模块的界面入口订阅。独立模块自身的数据仍与 `settings.json`、`library.json`、`progress.json` 分离。

## 5. 版本与兼容性约定

- `schema_version` 描述清单/索引文件结构，当前为 1。
- `protocol_version` 描述进程间 JSON-RPC 协议，当前为 1；不兼容版本在索引解析、清单加载和握手时都会明确拒绝。
- `min_app_version` 由安装器/宿主按 `app_version` 判断，不满足时给出所需版本与当前版本。
- 新增可选清单字段时应提供兼容默认值；删除/重命名字段或改变已有字段语义必须提升 `protocol_version` 或 `schema_version`。
