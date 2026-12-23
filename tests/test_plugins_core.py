"""Tests for the pure-Python plugin foundation (no Qt, no window, no display).

    py -3.12 -m unittest tests.test_plugins_core -v

Covers: manifest parsing/validation + SemVer compatibility, the plugin state
store and per-plugin config (including path-traversal defence), discovery of
builtin + user plugin directories, the load/enable/disable/unload lifecycle,
entry/theme registration cleanup, strict exception isolation at every stage,
dynamic-import isolation of plugin packages, and the guarantee that nothing
under ``minireader/plugins/`` imports a Qt binding.
"""

from __future__ import annotations

import abc
import ast
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from minireader import app_paths  # noqa: E402
from minireader.plugins import (  # noqa: E402
    CONFIG_FILE_NAME,
    MANIFEST_FILE_NAME,
    STATE_FILE_NAME,
    STATUS_DISABLED,
    STATUS_DISCOVERED,
    STATUS_ENABLED,
    STATUS_ERROR,
    STATUS_LOADED,
    PluginBase,
    PluginContext,
    PluginEntrySpec,
    PluginManager,
    PluginManifest,
    PluginManifestError,
    PluginRecord,
    PluginStateStore,
    is_compatible,
    is_valid_plugin_id,
    load_manifest,
    load_plugin_config,
    plugin_config_path,
    plugin_data_dir,
    save_plugin_config,
    user_plugins_dir,
)

# Tests deliberately trigger plugin failures; their expected warnings should not
# spam the unittest output.  assertLogs installs its own handler and still works.
logging.getLogger("minireader.plugins").addHandler(logging.NullHandler())

# ---------------------------------------------------------------------------
# reusable plugin sources
# ---------------------------------------------------------------------------

DEMO_SOURCE = """\
from minireader.plugins.base import PluginBase

class DemoPlugin(PluginBase):
    def __init__(self):
        self.calls = []

    def on_load(self, ctx):
        super().on_load(ctx)
        self.calls.append("on_load")

    def on_enable(self):
        self.calls.append("on_enable")

    def on_disable(self):
        self.calls.append("on_disable")

    def on_unload(self):
        self.calls.append("on_unload")

def create_plugin():
    return DemoPlugin()
"""

ENTRY_SOURCE = """\
from minireader.plugins.base import PluginBase

class EntryPlugin(PluginBase):
    def __init__(self):
        super().__init__()
        self.calls = []

    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("hello", "Say hello", "tooltip text", self.say_hello)
        ctx.register_entry("add", "Add", "", self.add)

    def say_hello(self, name="world"):
        self.calls.append(("hello", name))
        return "hi " + name

    def add(self, a, b):
        return a + b

def create_plugin():
    return EntryPlugin()
"""

DYNAMIC_SOURCE = """\
from minireader.plugins.base import PluginBase

class DynamicPlugin(PluginBase):
    def on_load(self, ctx):
        super().on_load(ctx)

    def on_enable(self):
        self.context.register_entry("dynamic", "First label", "", self.first)

    def first(self):
        return "first"

    def second(self):
        return "second"

    def replace(self):
        self.context.register_entry("dynamic", "Second label", "new tooltip", self.second)

    def drop_all(self):
        self.context.unregister_entries()

    def reinstall(self):
        self.context.register_entry("fresh", "Fresh", "", self.second)

def create_plugin():
    return DynamicPlugin()
"""

THEME_SOURCE = """\
from minireader.plugins.base import PluginBase

class ThemePlugin(PluginBase):
    def __init__(self):
        super().__init__()
        self.themes = []
        self.seen_current = []

    def on_load(self, ctx):
        super().on_load(ctx)
        self.seen_current.append(ctx.current_theme())
        ctx.on_theme_changed(self.on_theme)

    def on_theme(self, theme):
        self.themes.append(theme)

def create_plugin():
    return ThemePlugin()
"""

BAD_LOAD_SOURCE = """\
from minireader.plugins.base import PluginBase

class BadLoad(PluginBase):
    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("ghost", "Ghost", "", lambda: "ghost")
        ctx.on_theme_changed(lambda theme: None)
        raise ValueError("load boom")

def create_plugin():
    return BadLoad()
"""

BAD_ENABLE_SOURCE = """\
from minireader.plugins.base import PluginBase

class BadEnable(PluginBase):
    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("pre", "Pre", "", self.pre)

    def pre(self):
        return "pre"

    def on_enable(self):
        self.context.register_entry("late", "Late", "", self.late)
        raise RuntimeError("enable boom")

    def late(self):
        return "late"

def create_plugin():
    return BadEnable()
"""

BAD_DISABLE_SOURCE = """\
from minireader.plugins.base import PluginBase

class BadDisable(PluginBase):
    def __init__(self):
        super().__init__()
        self.calls = []

    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("bad", "Bad", "", self.act)

    def act(self):
        return "acted"

    def on_enable(self):
        self.calls.append("on_enable")

    def on_disable(self):
        self.calls.append("on_disable")
        raise RuntimeError("disable boom")

    def on_unload(self):
        self.calls.append("on_unload")

def create_plugin():
    return BadDisable()
"""

BAD_UNLOAD_SOURCE = """\
from minireader.plugins.base import PluginBase

class BadUnload(PluginBase):
    def __init__(self):
        super().__init__()
        self.calls = []

    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("bad", "Bad", "", lambda: "acted")

    def on_enable(self):
        self.calls.append("on_enable")

    def on_unload(self):
        self.calls.append("on_unload")
        raise RuntimeError("unload boom")

def create_plugin():
    return BadUnload()
"""

BAD_THEME_SOURCE = """\
from minireader.plugins.base import PluginBase

class BadTheme(PluginBase):
    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("badtheme", "Bad theme", "", lambda: "x")
        ctx.on_theme_changed(self.on_theme)

    def on_theme(self, theme):
        raise RuntimeError("theme boom")

def create_plugin():
    return BadTheme()
"""

BAD_CALLBACK_SOURCE = """\
from minireader.plugins.base import PluginBase

class BadCallback(PluginBase):
    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("explode", "Explode", "", self.explode)

    def explode(self):
        raise RuntimeError("callback boom")

def create_plugin():
    return BadCallback()
"""

HOSTCALL_SOURCE = """\
from minireader.plugins.base import PluginBase

class HostCallPlugin(PluginBase):
    def on_load(self, ctx):
        super().on_load(ctx)
        ctx.register_entry("open", "Open", "", self.ask_open)
        ctx.register_entry("info", "Info", "", self.say_info)
        ctx.register_entry("warn", "Warn", "", self.say_warn)

    def ask_open(self, book):
        self.context.open_book(book)
        return "opened"

    def say_info(self):
        self.context.show_message("Title", "Message")

    def say_warn(self):
        self.context.show_message("Careful", "Something", "warning")

def create_plugin():
    return HostCallPlugin()
"""

CONFIG_SOURCE = """\
from minireader.plugins.base import PluginBase

class ConfigPlugin(PluginBase):
    def __init__(self):
        super().__init__()
        self.data_dir = ""
        self.config = None

    def on_load(self, ctx):
        super().on_load(ctx)
        self.data_dir = str(ctx.get_data_dir())
        self.config = ctx.load_config()

    def store(self, data):
        result = self.context.save_config(data)
        self.config = self.context.load_config()
        return result

def create_plugin():
    return ConfigPlugin()
"""

FRESH_SOURCE = """\
from minireader.plugins.base import PluginBase
from .helper import VALUE

class FreshPlugin(PluginBase):
    def on_load(self, ctx):
        super().on_load(ctx)
        self.value = VALUE

def create_plugin():
    return FreshPlugin()
"""


# ---------------------------------------------------------------------------
# base fixture
# ---------------------------------------------------------------------------

class PluginTestBase(unittest.TestCase):
    """Per-test temp workspace; env redirected so real user data is untouched."""

    def setUp(self) -> None:
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="mr-plugins-test-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self._env_backup = {
            name: os.environ.get(name) for name in ("APPDATA", "XDG_CONFIG_HOME")
        }
        os.environ["APPDATA"] = str(self.tmp / "appdata")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xdg")
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        for name, value in self._env_backup.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    # -- fixture helpers -------------------------------------------------
    def write_plugin(
        self,
        root: Path | str,
        plugin_id: str,
        *,
        source: str | None = DEMO_SOURCE,
        dirname: str | None = None,
        entry: str | None = None,
        name: str | None = None,
        version: str = "1.0.0",
        min_app_version: str | None = None,
        extra_files: dict[str, str] | None = None,
        manifest_extra: dict | None = None,
        source_name: str = "plugin.py",
    ) -> Path:
        """Materialise a plugin directory (manifest + source + helper files)."""
        directory = Path(root) / (dirname or plugin_id)
        directory.mkdir(parents=True, exist_ok=True)
        manifest: dict = {
            "id": plugin_id,
            "name": name if name is not None else f"Test {plugin_id}",
            "version": version,
        }
        if entry is not None:
            manifest["entry"] = entry
        if min_app_version is not None:
            manifest["min_app_version"] = min_app_version
        if manifest_extra:
            manifest.update(manifest_extra)
        (directory / MANIFEST_FILE_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if source is not None:
            target = directory / source_name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
        for relative, content in (extra_files or {}).items():
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
        return directory

    def make_manager(self, **overrides) -> PluginManager:
        """A manager rooted at temp dirs; plugin data goes under tmp/state."""
        kwargs = dict(
            builtin_dir=self.tmp / "builtin",
            user_dir=self.tmp / "user",
            app_version="1.0.1",
            state_store=PluginStateStore(self.tmp / "state" / STATE_FILE_NAME),
        )
        kwargs.update(overrides)
        return PluginManager(**kwargs)

    def make_recording_manager(self, **overrides):
        """Manager plus a tiny fake host registry tracking active entries."""
        active: list[PluginEntrySpec] = []
        events: list[tuple[str, str, str]] = []

        def register(spec: PluginEntrySpec) -> None:
            active.append(spec)
            events.append(("register", spec.plugin_id, spec.entry_id))

        def unregister(spec: PluginEntrySpec) -> None:
            events.append(("unregister", spec.plugin_id, spec.entry_id))
            for index, item in enumerate(active):
                if item is spec or (
                    item.plugin_id == spec.plugin_id
                    and item.entry_id == spec.entry_id
                    and item.label == spec.label
                ):
                    del active[index]
                    break

        kwargs = dict(
            register_entry_cb=register,
            unregister_entry_cb=unregister,
        )
        kwargs.update(overrides)
        manager = self.make_manager(**kwargs)
        return manager, active, events


# ---------------------------------------------------------------------------
# manifest.py
# ---------------------------------------------------------------------------

class ManifestTests(PluginTestBase):
    def manifest_dir(self, payload, name: str = "case") -> Path:
        directory = self.tmp / "manifest-cases" / name
        directory.mkdir(parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        (directory / MANIFEST_FILE_NAME).write_text(text, encoding="utf-8")
        return directory

    def minimal(self, **overrides) -> dict:
        data = {"id": "demo-plugin", "name": "Demo", "version": "1.0.0"}
        data.update(overrides)
        return data

    # -- happy path ------------------------------------------------------
    def test_minimal_manifest_gets_documented_defaults(self) -> None:
        manifest = load_manifest(self.manifest_dir(self.minimal()))
        self.assertIsInstance(manifest, PluginManifest)
        self.assertEqual(manifest.id, "demo-plugin")
        self.assertEqual(manifest.name, "Demo")
        self.assertEqual(manifest.version, "1.0.0")
        self.assertEqual(manifest.author, "")
        self.assertEqual(manifest.description, "")
        self.assertEqual(manifest.min_app_version, "1.0.0")
        self.assertEqual(manifest.entry, "plugin:create_plugin")
        self.assertEqual(manifest.capabilities, ())
        self.assertEqual(manifest.settings_schema, {})

    def test_full_manifest_round_trips_all_fields(self) -> None:
        data = {
            "id": "full_plugin-1",
            "name": "Full Plugin",
            "version": "2.3.4-beta.1+build.7",
            "author": "Someone",
            "description": "Does useful things",
            "min_app_version": "1.2.0",
            "entry": "pkg.mod:Factory.create",
            "capabilities": ["ui.entries", "open_book"],
            "settings_schema": {
                "type": "object",
                "properties": {"greeting": {"type": "string", "default": "hi"}},
            },
        }
        manifest = load_manifest(self.manifest_dir(data))
        self.assertEqual(manifest.id, data["id"])
        self.assertEqual(manifest.name, data["name"])
        self.assertEqual(manifest.version, data["version"])
        self.assertEqual(manifest.author, data["author"])
        self.assertEqual(manifest.description, data["description"])
        self.assertEqual(manifest.min_app_version, data["min_app_version"])
        self.assertEqual(manifest.entry, data["entry"])
        self.assertEqual(manifest.capabilities, ("ui.entries", "open_book"))
        self.assertIsInstance(manifest.capabilities, tuple)
        self.assertEqual(manifest.settings_schema, data["settings_schema"])

    def test_load_manifest_accepts_str_or_path_and_utf8_bom(self) -> None:
        directory = self.manifest_dir(self.minimal(), name="bom")
        raw = (directory / MANIFEST_FILE_NAME).read_bytes()
        (directory / MANIFEST_FILE_NAME).write_bytes(b"\xef\xbb\xbf" + raw)
        for argument in (directory, str(directory)):
            with self.subTest(argument=type(argument).__name__):
                self.assertEqual(load_manifest(argument).id, "demo-plugin")

    def test_unknown_manifest_fields_are_ignored(self) -> None:
        manifest = load_manifest(
            self.manifest_dir(self.minimal(future_field={"x": 1}, homepage="https://example"))
        )
        self.assertEqual(manifest.id, "demo-plugin")

    def test_settings_schema_defaults_are_not_shared_between_instances(self) -> None:
        first = load_manifest(self.manifest_dir(self.minimal(), name="one"))
        second = load_manifest(self.manifest_dir(self.minimal(), name="two"))
        self.assertIsNot(first.settings_schema, second.settings_schema)
        first.settings_schema["mutated"] = True
        self.assertEqual(second.settings_schema, {})

    # -- broken manifests ------------------------------------------------
    def test_missing_manifest_file_raises_clear_error(self) -> None:
        directory = self.tmp / "empty-plugin-dir"
        directory.mkdir(parents=True)
        with self.assertRaises(PluginManifestError) as caught:
            load_manifest(directory)
        self.assertIn("plugin.json", str(caught.exception))

    def test_missing_required_fields_are_named_in_the_error(self) -> None:
        for field in ("id", "name", "version"):
            data = self.minimal()
            del data[field]
            with self.subTest(field=field):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(self.manifest_dir(data, name=f"missing-{field}"))
                self.assertIn(field, str(caught.exception))
                self.assertIn("missing", str(caught.exception).lower())

    def test_invalid_json_raises_manifest_error(self) -> None:
        for index, text in enumerate(("{not json", "", "{\"id\": \"x\",}")):
            with self.subTest(text=text):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(self.manifest_dir(text, name=f"bad-json-{index}"))
                self.assertIn("JSON", str(caught.exception))

    def test_non_object_json_raises_manifest_error(self) -> None:
        for index, text in enumerate(("[]", "null", '"just a string"', "42")):
            with self.subTest(text=text):
                with self.assertRaises(PluginManifestError):
                    load_manifest(self.manifest_dir(text, name=f"non-object-{index}"))

    def test_invalid_ids_are_rejected(self) -> None:
        invalid_ids = [
            "", " ", "bad id", "bad/id", "bad\\id", "..", "../evil", "a.b",
            "插件", "naïve", "a\n", "a\tb", "a:b", "id!", "id$",
        ]
        for index, bad_id in enumerate(invalid_ids):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(self.manifest_dir(self.minimal(id=bad_id), name=f"bad-id-{index}"))
                self.assertIn("id", str(caught.exception))

    def test_valid_id_alphabet_is_accepted(self) -> None:
        for index, good_id in enumerate(("a", "A-b_9", "123", "___", "P-1_x")):
            with self.subTest(good_id=good_id):
                manifest = load_manifest(
                    self.manifest_dir(self.minimal(id=good_id), name=f"ok-id-{index}")
                )
                self.assertEqual(manifest.id, good_id)
                self.assertTrue(is_valid_plugin_id(good_id))

    def test_invalid_versions_are_rejected(self) -> None:
        invalid_versions = [
            "", "1", "1.0", "v1.0.0", "01.0.0", "1.0.0.0", "banana",
            "1.0.0-", "1.0.0+", "1.0.x", "1.0.0.0-rc.1", "1.0.0 rc1",
        ]
        for index, bad_version in enumerate(invalid_versions):
            with self.subTest(version=bad_version):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(
                        self.manifest_dir(
                            self.minimal(version=bad_version), name=f"bad-version-{index}"
                        )
                    )
                self.assertIn("version", str(caught.exception))

    def test_valid_semver_versions_are_accepted(self) -> None:
        for index, good_version in enumerate(
            ("0.0.0", "1.2.3", "1.2.3-rc.1", "1.2.3+build.5", "1.2.3-beta+exp.sha")
        ):
            with self.subTest(version=good_version):
                manifest = load_manifest(
                    self.manifest_dir(
                        self.minimal(version=good_version), name=f"ok-version-{index}"
                    )
                )
                self.assertEqual(manifest.version, good_version)

    def test_invalid_min_app_version_is_rejected(self) -> None:
        with self.assertRaises(PluginManifestError) as caught:
            load_manifest(self.manifest_dir(self.minimal(min_app_version="1.0")))
        self.assertIn("min_app_version", str(caught.exception))

    def test_invalid_entry_forms_are_rejected(self) -> None:
        invalid_entries = [
            "", "plugin", ":create", "plugin:", "plugin:create()", "plugin:create:extra",
            "../evil:create", "a/b:create", "a..b:create", "plugin:a..b", "plugin-a:create",
            "plugin:create-plugin", " plugin:create", "plugin:create ",
        ]
        for index, bad_entry in enumerate(invalid_entries):
            with self.subTest(entry=bad_entry):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(
                        self.manifest_dir(
                            self.minimal(entry=bad_entry), name=f"bad-entry-{index}"
                        )
                    )
                self.assertIn("entry", str(caught.exception))

    def test_dotted_module_and_attribute_entry_forms_are_accepted(self) -> None:
        for index, good_entry in enumerate(
            ("plugin:create_plugin", "pkg.mod:create_plugin", "plugin:Factory.create")
        ):
            with self.subTest(entry=good_entry):
                manifest = load_manifest(
                    self.manifest_dir(self.minimal(entry=good_entry), name=f"ok-entry-{index}")
                )
                self.assertEqual(manifest.entry, good_entry)

    def test_non_string_fields_are_rejected(self) -> None:
        for index, (field, value) in enumerate(
            (
                ("name", 123),
                ("version", 1),
                ("author", ["x"]),
                ("description", {"x": 1}),
                ("entry", 42),
                ("min_app_version", None),
            )
        ):
            data = self.minimal()
            data[field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(self.manifest_dir(data, name=f"bad-type-{index}"))
                self.assertIn(field, str(caught.exception))

    def test_empty_name_is_rejected(self) -> None:
        for index, bad_name in enumerate(("", "   ")):
            with self.subTest(name=bad_name):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(self.manifest_dir(self.minimal(name=bad_name), name=f"bad-name-{index}"))
                self.assertIn("name", str(caught.exception))

    def test_invalid_capabilities_are_rejected(self) -> None:
        for index, bad_caps in enumerate(("ui.entries", {"a": 1}, [1, 2], None)):
            with self.subTest(capabilities=bad_caps):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(
                        self.manifest_dir(self.minimal(capabilities=bad_caps), name=f"bad-caps-{index}")
                    )
                self.assertIn("capabilities", str(caught.exception))

    def test_invalid_settings_schema_is_rejected(self) -> None:
        for index, bad_schema in enumerate(([], "object", 42, None)):
            with self.subTest(schema=bad_schema):
                with self.assertRaises(PluginManifestError) as caught:
                    load_manifest(
                        self.manifest_dir(
                            self.minimal(settings_schema=bad_schema), name=f"bad-schema-{index}"
                        )
                    )
                self.assertIn("settings_schema", str(caught.exception))

    def test_direct_construction_validates_too(self) -> None:
        with self.assertRaises(PluginManifestError):
            PluginManifest(id="", name="N", version="1.0.0")
        with self.assertRaises(PluginManifestError):
            PluginManifest(id="ok", name="", version="1.0.0")
        with self.assertRaises(PluginManifestError):
            PluginManifest(id="ok", name="N", version="1.0")
        with self.assertRaises(PluginManifestError):
            PluginManifest(id="ok", name="N", version="1.0.0", entry="no-colon")
        manifest = PluginManifest(id="ok", name="N", version="1.0.0", capabilities=["a", "b"])
        self.assertEqual(manifest.capabilities, ("a", "b"))

    # -- compatibility ---------------------------------------------------
    def test_is_compatible_table(self) -> None:
        cases = [
            ("1.0.0", "1.0.0", True),
            ("1.0.0", "1.0.1", True),
            ("1.0.0", "1.1.0", True),
            ("1.0.0", "2.0.0", True),
            ("1.9.9", "1.10.0", True),   # numeric, not lexicographic comparison
            ("1.10.0", "1.9.9", False),
            ("2.0.0", "1.99.99", False),
            ("0.9.0", "1.0.0", True),
            ("1.0.0-alpha", "1.0.0", True),
            ("1.0.0", "1.0.0-rc.1", False),
            ("1.0.0-alpha", "1.0.0-beta", True),
            ("1.0.0-rc.2", "1.0.0-rc.10", True),
            ("1.0.0-rc.10", "1.0.0-rc.2", False),
            ("1.0.0-1", "1.0.0-alpha", True),
            ("1.0.0-alpha.1", "1.0.0-alpha.beta", True),
            ("1.0.0-alpha", "1.0.0-alpha.1", True),
            ("1.0.0+build.1", "1.0.0+build.2", True),
            ("1.0.0", "1.0.0+build.5", True),
            ("not-a-version", "1.0.0", False),
            ("1.0.0", "not-a-version", False),
            ("1.0", "1.0.0", False),
            ("1.0.0", "1.0", False),
            ("", "1.0.0", False),
        ]
        for required, current, expected in cases:
            with self.subTest(required=required, current=current):
                self.assertIs(is_compatible(required, current), expected)


# ---------------------------------------------------------------------------
# storage.py
# ---------------------------------------------------------------------------

class StorageTests(PluginTestBase):
    def test_user_plugins_dir_is_under_user_data_dir_and_created(self) -> None:
        path = user_plugins_dir()
        self.assertEqual(path, app_paths.user_data_dir() / "plugins")
        self.assertTrue(path.is_dir())

    def test_plugin_data_dir_is_created_and_per_plugin(self) -> None:
        first = plugin_data_dir("alpha")
        second = plugin_data_dir("beta")
        root = app_paths.user_data_dir()
        self.assertEqual(first, root / "plugin_data" / "alpha")
        self.assertEqual(second, root / "plugin_data" / "beta")
        self.assertTrue(first.is_dir())
        self.assertTrue(second.is_dir())
        self.assertNotEqual(first, second)
        # 不允许的 id 必须在建目录之前失败
        with self.assertRaises(ValueError):
            plugin_data_dir("../alpha")

    def test_path_traversal_ids_are_rejected_everywhere(self) -> None:
        bad_ids = [
            "../evil", "..", ".", "a/b", "a\\b", "a/../../evil", "", " ",
            "id with space", "a.b", "café", "x*y", "x\0y", "C:\\Windows",
            "/etc/passwd",
        ]
        store = PluginStateStore(self.tmp / "state" / STATE_FILE_NAME)
        for bad_id in bad_ids:
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    plugin_data_dir(bad_id)
                with self.assertRaises(ValueError):
                    load_plugin_config(bad_id)
                with self.assertRaises(ValueError):
                    save_plugin_config(bad_id, {})
                with self.assertRaises(ValueError):
                    plugin_config_path(bad_id)
                with self.assertRaises(ValueError):
                    store.set_enabled(bad_id, True)
                with self.assertRaises(ValueError):
                    store.is_enabled(bad_id)
        # Nothing escaped, and invalid state writes created no file.
        self.assertFalse((self.tmp / "evil").exists())
        self.assertFalse((self.tmp / "appdata" / "evil").exists())
        self.assertFalse(store.path.exists())

    def test_config_round_trip_is_atomic_and_per_plugin(self) -> None:
        alpha_data = {"answer": 42, "nested": {"flag": True}, "中文": ["值", 1.5]}
        ok, message = save_plugin_config("alpha", alpha_data)
        self.assertEqual((ok, message), (True, ""))
        alpha_file = plugin_data_dir("alpha") / CONFIG_FILE_NAME
        self.assertTrue(alpha_file.is_file())
        self.assertEqual(json.loads(alpha_file.read_text(encoding="utf-8")), alpha_data)
        self.assertEqual(load_plugin_config("alpha"), alpha_data)
        # only the config file (no temp leftovers) is in the data directory
        self.assertEqual(sorted(p.name for p in alpha_file.parent.iterdir()), [CONFIG_FILE_NAME])
        # another plugin is independent
        self.assertEqual(save_plugin_config("beta", {"answer": 7}), (True, ""))
        self.assertEqual(load_plugin_config("beta"), {"answer": 7})
        self.assertEqual(load_plugin_config("alpha"), alpha_data)
        # overwrite
        self.assertEqual(save_plugin_config("alpha", {"answer": 43}), (True, ""))
        self.assertEqual(load_plugin_config("alpha"), {"answer": 43})
        self.assertEqual(load_plugin_config("beta"), {"answer": 7})

    def test_config_reads_tolerate_missing_corrupt_and_odd_files(self) -> None:
        self.assertEqual(load_plugin_config("missing"), {})
        path = plugin_data_dir("broken") / CONFIG_FILE_NAME
        path.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(load_plugin_config("broken"), {})
        path.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(load_plugin_config("broken"), {})
        path.write_text('"a string"', encoding="utf-8")
        self.assertEqual(load_plugin_config("broken"), {})
        # valid UTF-8 with BOM (Notepad-style) is accepted
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"ok": True}).encode("utf-8"))
        self.assertEqual(load_plugin_config("broken"), {"ok": True})
        # a corrupt file is repaired by the next save
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(save_plugin_config("broken", {"fixed": 1}), (True, ""))
        self.assertEqual(load_plugin_config("broken"), {"fixed": 1})

    def test_config_save_rejects_non_dict_and_unserialisable_values(self) -> None:
        ok, message = save_plugin_config("cfg", [1, 2])  # type: ignore[arg-type]
        self.assertFalse(ok)
        self.assertTrue(message)
        self.assertFalse((plugin_data_dir("cfg") / CONFIG_FILE_NAME).exists())
        for bad in ({"x": object()}, {"x": {1, 2, 3}}, {"x": float("nan")}):
            with self.subTest(bad=repr(bad)):
                ok, message = save_plugin_config("cfg", bad)
                self.assertFalse(ok)
                self.assertTrue(message)
        # A previously valid config survives a failed save unchanged.
        self.assertEqual(save_plugin_config("cfg", {"keep": "me"}), (True, ""))
        with self.subTest("valid survives failed overwrite"):
            # object() values fail serialisation; the atomic writer must not touch the file.
            ok, _ = save_plugin_config("cfg", {"x": object()})
            self.assertFalse(ok)
            self.assertEqual(load_plugin_config("cfg"), {"keep": "me"})

    def test_plugin_files_do_not_touch_host_settings_files(self) -> None:
        root = app_paths.user_data_dir()
        host_bytes = {}
        for name in ("settings.json", "library.json", "progress.json"):
            target = root / name
            target.write_text('{"owner": "host", "value": 1}\n', encoding="utf-8")
            host_bytes[name] = target.read_bytes()
        save_plugin_config("alpha", {"theme": "plugin-owned"})
        load_plugin_config("alpha")
        store = PluginStateStore()
        self.assertEqual(store.set_enabled("alpha", True), (True, ""))
        self.assertEqual(store.set_enabled("alpha", False), (True, ""))
        for name, before in host_bytes.items():
            self.assertEqual((root / name).read_bytes(), before, name)
        self.assertEqual(
            sorted(p.name for p in root.glob("*.json")),
            ["library.json", "plugins_state.json", "progress.json", "settings.json"],
        )
        # the plugin's own config is not merged into the host state file
        state = json.loads((root / STATE_FILE_NAME).read_text(encoding="utf-8"))
        self.assertNotIn("theme", json.dumps(state))

    def test_state_store_default_location_and_round_trip(self) -> None:
        store = PluginStateStore()
        self.assertEqual(store.path, app_paths.user_data_dir() / STATE_FILE_NAME)
        self.assertEqual(store.base_dir, app_paths.user_data_dir())
        self.assertFalse(store.path.exists())
        self.assertFalse(store.is_enabled("alpha"))
        self.assertEqual(store.enabled_ids(), set())
        self.assertEqual(store.all(), {})

        self.assertEqual(store.set_enabled("alpha", True), (True, ""))
        self.assertTrue(store.path.is_file())
        self.assertTrue(store.is_enabled("alpha"))
        self.assertEqual(store.enabled_ids(), {"alpha"})
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        self.assertIs(raw["plugins"]["alpha"]["enabled"], True)

        self.assertEqual(store.set_enabled("beta", False), (True, ""))
        self.assertEqual(store.all(), {"alpha": True, "beta": False})
        self.assertTrue(store.is_enabled("alpha"), "writing beta must not drop alpha")
        self.assertEqual(store.enabled_ids(), {"alpha"})
        # a fresh store instance sees what was persisted on disk
        self.assertEqual(PluginStateStore().all(), {"alpha": True, "beta": False})
        self.assertEqual(store.set_enabled("alpha", False), (True, ""))
        self.assertEqual(store.enabled_ids(), set())
        self.assertEqual(store.all(), {"alpha": False, "beta": False})
        # no temp files left behind
        self.assertEqual(list(store.path.parent.glob("*.tmp")), [])

    def test_state_store_accepts_file_or_directory_paths(self) -> None:
        as_dir = PluginStateStore(self.tmp / "state-dir")
        self.assertEqual(as_dir.path, self.tmp / "state-dir" / STATE_FILE_NAME)
        as_file = PluginStateStore(self.tmp / "nested" / "my_state.json")
        self.assertEqual(as_file.path, self.tmp / "nested" / "my_state.json")
        via_kw = PluginStateStore(base_dir=self.tmp / "via-kw")
        self.assertEqual(via_kw.path, self.tmp / "via-kw" / STATE_FILE_NAME)
        existing = self.tmp / "existing-dir"
        existing.mkdir()
        self.assertEqual(PluginStateStore(existing).path, existing / STATE_FILE_NAME)
        with self.assertRaises(ValueError):
            PluginStateStore(self.tmp / "x.json", base_dir=self.tmp)

        as_file.set_enabled("alpha", True)
        # any store constructed with that exact file path sees the same state
        self.assertTrue(PluginStateStore(as_file.path).is_enabled("alpha"))
        self.assertTrue(PluginStateStore(str(as_file.path)).is_enabled("alpha"))
        # a directory path always means <dir>/plugins_state.json, not my_state.json
        self.assertEqual(
            PluginStateStore(as_file.path.parent).path,
            as_file.path.parent / STATE_FILE_NAME,
        )
        self.assertFalse(PluginStateStore(as_file.path.parent).is_enabled("alpha"))
        # base_dir keyword behaves the same as the directory form
        via_kw.set_enabled("beta", True)
        self.assertEqual(via_kw.path, self.tmp / "via-kw" / STATE_FILE_NAME)
        self.assertTrue(PluginStateStore(self.tmp / "via-kw").is_enabled("beta"))

    def test_state_store_tolerates_corrupt_and_odd_files(self) -> None:
        store = PluginStateStore(self.tmp / "state.json")
        store.path.write_text("{broken json", encoding="utf-8")
        self.assertEqual(store.all(), {})
        self.assertFalse(store.is_enabled("alpha"))
        self.assertEqual(store.set_enabled("alpha", True), (True, ""))
        self.assertEqual(store.all(), {"alpha": True})
        # wrong types / invalid ids inside the file are skipped, valid siblings kept
        store.path.write_text(
            json.dumps(
                {
                    "plugins": {
                        "alpha": {"enabled": "yes"},
                        "bad id": {"enabled": True},
                        "beta": {"enabled": True},
                        "gamma": {"enabled": False},
                        "delta": True,
                        "epsilon": 1,
                    }
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(store.all(), {"beta": True, "gamma": False, "delta": True})
        self.assertEqual(store.enabled_ids(), {"beta", "delta"})
        # a flat hand-written map (no "plugins" wrapper) is understood too
        store.path.write_text(json.dumps({"flat": {"enabled": True}, "other": False}), encoding="utf-8")
        self.assertEqual(store.all(), {"flat": True, "other": False})
        # ... and a write normalises it to the wrapped format while preserving entries
        self.assertEqual(store.set_enabled("third", True), (True, ""))
        raw = json.loads(store.path.read_text(encoding="utf-8"))
        self.assertIn("plugins", raw)
        self.assertEqual(store.all(), {"flat": True, "other": False, "third": True})
        # non-object JSON is ignored
        store.path.write_text("[]", encoding="utf-8")
        self.assertEqual(store.all(), {})

    def test_state_store_validates_arguments(self) -> None:
        store = PluginStateStore(self.tmp / "state.json")
        with self.assertRaises(TypeError):
            store.set_enabled("alpha", "yes")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            store.set_enabled("alpha", 1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            store.set_enabled("../escape", True)
        with self.assertRaises(ValueError):
            store.is_enabled("bad id")
        self.assertFalse(store.path.exists())

    def test_state_store_reports_write_failures_instead_of_raising(self) -> None:
        store = PluginStateStore(self.tmp / "blocked" / STATE_FILE_NAME)
        # Make the destination path a directory so os.replace must fail.
        store.path.mkdir(parents=True)
        ok, message = store.set_enabled("alpha", True)
        self.assertFalse(ok)
        self.assertTrue(message)
        self.assertFalse(store.is_enabled("alpha"))

    def test_config_read_reports_no_crash_when_data_dir_is_a_file(self) -> None:
        root = app_paths.user_data_dir()
        (root / "plugin_data").mkdir(parents=True, exist_ok=True)
        (root / "plugin_data" / "blocked").write_text("I am a file", encoding="utf-8")
        self.assertEqual(load_plugin_config("blocked"), {})
        ok, message = save_plugin_config("blocked", {"a": 1})
        self.assertFalse(ok)
        self.assertTrue(message)


# ---------------------------------------------------------------------------
# manager.discover
# ---------------------------------------------------------------------------

class ManagerDiscoveryTests(PluginTestBase):
    def test_discover_scans_builtin_then_user_and_skips_non_plugins(self) -> None:
        builtin = self.tmp / "builtin"
        user = self.tmp / "user"
        alpha_dir = self.write_plugin(builtin, "alpha")
        beta_dir = self.write_plugin(builtin, "beta")
        gamma_dir = self.write_plugin(user, "gamma")
        # stray things that are not plugins: a dir without plugin.json and a file
        (builtin / "not-a-plugin").mkdir(parents=True)
        (builtin / "not-a-plugin" / "readme.txt").write_text("hi", encoding="utf-8")
        (user / "loose.txt").write_text("hi", encoding="utf-8")

        manager = self.make_manager()
        records = manager.discover()
        self.assertEqual([r.plugin_id for r in records], ["alpha", "beta", "gamma"])
        self.assertEqual([r.source for r in records], ["builtin", "builtin", "user"])
        self.assertEqual([r.path for r in records], [alpha_dir, beta_dir, gamma_dir])
        for record in records:
            self.assertIsInstance(record, PluginRecord)
            self.assertEqual(record.status, STATUS_DISCOVERED)
            self.assertFalse(record.enabled)
            self.assertIsNone(record.instance)
            self.assertIsNone(record.context)
            self.assertEqual(record.error, "")
            self.assertEqual(record.manifest.id, record.plugin_id)
        self.assertEqual(manager.records, {r.plugin_id: r for r in records})
        self.assertEqual(manager.warnings, [])
        self.assertEqual(manager.get_record("alpha").path, alpha_dir)
        self.assertIsNone(manager.get_record("nope"))

        # discover again: same records, no duplicates, runtime state untouched
        again = manager.discover()
        self.assertEqual([id(r) for r in again], [id(r) for r in records])
        self.assertEqual(len(manager.records), 3)

    def test_discover_handles_missing_directories(self) -> None:
        manager = self.make_manager(
            builtin_dir=self.tmp / "no-such-builtin",
            user_dir=self.tmp / "no-such-parent" / "user",
        )
        self.assertEqual(manager.discover(), [])
        self.assertEqual(manager.records, {})
        self.assertFalse((self.tmp / "no-such-builtin").exists())

    def test_discover_duplicate_ids_builtin_wins_and_warning_is_logged(self) -> None:
        builtin = self.tmp / "builtin"
        user = self.tmp / "user"
        builtin_dir = self.write_plugin(builtin, "dup", name="Builtin Dup")
        self.write_plugin(user, "dup", name="User Dup")
        self.write_plugin(user, "solo")
        manager = self.make_manager()
        with self.assertLogs("minireader.plugins.manager", level="WARNING") as logs:
            records = manager.discover()
        self.assertEqual([r.plugin_id for r in records], ["dup", "solo"])
        dup = manager.get_record("dup")
        self.assertEqual(dup.source, "builtin")
        self.assertEqual(dup.path, builtin_dir)
        self.assertEqual(dup.manifest.name, "Builtin Dup")
        self.assertEqual(manager.get_record("solo").source, "user")
        self.assertEqual(len(manager.warnings), 1)
        self.assertIn("dup", manager.warnings[0])
        self.assertIn("duplicate", manager.warnings[0].lower())
        self.assertTrue(any("dup" in line for line in logs.output))

    def test_discover_duplicate_within_user_dir_keeps_first_in_name_order(self) -> None:
        user = self.tmp / "user"
        self.write_plugin(user, "same", name="First Copy", dirname="a-first")
        self.write_plugin(user, "same", name="Second Copy", dirname="b-second")
        manager = self.make_manager()
        records = manager.discover()
        self.assertEqual([r.plugin_id for r in records], ["same"])
        self.assertEqual(records[0].manifest.name, "First Copy")
        self.assertEqual(records[0].path.name, "a-first")
        self.assertEqual(len(manager.warnings), 1)

    def test_discover_skips_invalid_manifests_with_warning_and_no_crash(self) -> None:
        builtin = self.tmp / "builtin"
        good_dir = self.write_plugin(builtin, "good")
        broken = builtin / "broken-json"
        broken.mkdir(parents=True)
        (broken / MANIFEST_FILE_NAME).write_text("{ this is not json", encoding="utf-8")
        bad_id = builtin / "bad-id"
        bad_id.mkdir(parents=True)
        (bad_id / MANIFEST_FILE_NAME).write_text(
            json.dumps({"id": "../evil", "name": "Evil", "version": "1.0.0"}), encoding="utf-8"
        )
        missing = builtin / "missing-manifest"
        missing.mkdir(parents=True)
        (missing / "plugin.py").write_text("raise RuntimeError('must not be imported')\n", encoding="utf-8")

        manager = self.make_manager()
        records = manager.discover()
        self.assertEqual([r.plugin_id for r in records], ["good"])
        self.assertEqual(records[0].path, good_dir)
        self.assertEqual(len(manager.warnings), 2)
        joined = "\n".join(manager.warnings)
        self.assertIn("broken-json", joined)
        self.assertIn("bad-id", joined)
        self.assertNotIn("../evil", manager.records)
        # a broken manifest never crashed the scan and never imported its code
        self.assertEqual(manager.load_plugin("good").status, STATUS_LOADED)

    def test_discover_preserves_runtime_state_and_forgets_removed_plugins(self) -> None:
        builtin = self.tmp / "builtin"
        alpha_dir = self.write_plugin(builtin, "alpha")
        beta_dir = self.write_plugin(builtin, "beta")
        manager = self.make_manager()
        manager.discover()
        alpha = manager.enable_plugin("alpha")
        self.assertEqual(alpha.status, STATUS_ENABLED)
        alpha_instance = alpha.instance

        again = manager.discover()
        self.assertEqual([r.plugin_id for r in again], ["alpha", "beta"])
        self.assertIs(manager.get_record("alpha"), alpha)
        self.assertEqual(manager.get_record("alpha").status, STATUS_ENABLED)
        self.assertIs(manager.get_record("alpha").instance, alpha_instance)
        self.assertEqual(manager.get_record("beta").status, STATUS_DISCOVERED)

        shutil.rmtree(beta_dir)
        self.assertEqual([r.plugin_id for r in manager.discover()], ["alpha"])
        self.assertNotIn("beta", manager.records)

        shutil.rmtree(alpha_dir)
        self.assertEqual(manager.discover(), [])
        self.assertEqual(manager.records, {})
        self.assertIn("on_unload", alpha_instance.calls)
        self.assertIsNone(manager.get_record("alpha"))

    def test_saved_state_alone_does_not_load_anything_during_discover(self) -> None:
        self.write_plugin(self.tmp / "builtin", "alpha")
        manager = self.make_manager()
        manager.state_store.set_enabled("alpha", True)
        records = manager.discover()
        self.assertEqual(records[0].status, STATUS_DISCOVERED)
        self.assertFalse(records[0].enabled)
        self.assertIsNone(records[0].instance)


# ---------------------------------------------------------------------------
# manager lifecycle
# ---------------------------------------------------------------------------

class ManagerLifecycleTests(PluginTestBase):
    def test_full_lifecycle_order_status_and_persistence(self) -> None:
        self.write_plugin(self.tmp / "builtin", "demo")
        manager = self.make_manager()
        manager.discover()
        record = manager.load_plugin("demo")
        self.assertEqual(record.status, STATUS_LOADED)
        self.assertEqual(record.error, "")
        self.assertFalse(record.enabled)
        self.assertEqual(record.instance.calls, ["on_load"])
        self.assertIs(record.instance.context, record.context)
        self.assertEqual(record.context.plugin_id, "demo")
        self.assertEqual(record.instance.get_status(), {"plugin_id": "demo", "loaded": True})
        self.assertFalse(manager.state_store.is_enabled("demo"))
        self.assertEqual(manager.get_entries(), [])

        record = manager.enable_plugin("demo")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertTrue(record.enabled)
        self.assertEqual(record.error, "")
        self.assertEqual(record.instance.calls, ["on_load", "on_enable"])
        self.assertTrue(manager.state_store.is_enabled("demo"))
        # the flag is on disk, not just in memory
        self.assertIn('"enabled": true', (self.tmp / "state" / STATE_FILE_NAME).read_text(encoding="utf-8"))
        instance = record.instance

        record = manager.disable_plugin("demo")
        self.assertEqual(record.status, STATUS_DISABLED)
        self.assertFalse(record.enabled)
        self.assertIs(record.instance, instance, "disable keeps the instance loaded")
        self.assertEqual(instance.calls, ["on_load", "on_enable", "on_disable"])
        self.assertFalse(manager.state_store.is_enabled("demo"))

        record = manager.enable_plugin("demo")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertTrue(record.enabled)
        self.assertIs(record.instance, instance)
        self.assertEqual(instance.calls, ["on_load", "on_enable", "on_disable", "on_enable"])
        self.assertTrue(manager.state_store.is_enabled("demo"))

        record = manager.unload_plugin("demo")
        self.assertEqual(record.status, STATUS_DISCOVERED)
        self.assertFalse(record.enabled)
        self.assertIsNone(record.instance)
        self.assertIsNone(record.context)
        self.assertIn("on_unload", instance.calls)
        self.assertEqual(instance.calls.count("on_load"), 1)
        self.assertFalse(manager.state_store.is_enabled("demo"))
        self.assertIn("demo", manager.records, "an unloaded plugin is still discovered")

    def test_enable_plugin_loads_first_when_needed(self) -> None:
        self.write_plugin(self.tmp / "builtin", "demo")
        manager = self.make_manager()
        manager.discover()
        record = manager.enable_plugin("demo")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertEqual(record.instance.calls, ["on_load", "on_enable"])
        self.assertTrue(record.enabled)

    def test_repeated_calls_are_idempotent(self) -> None:
        self.write_plugin(self.tmp / "builtin", "demo")
        manager = self.make_manager()
        manager.discover()
        first = manager.load_plugin("demo")
        second = manager.load_plugin("demo")
        self.assertIs(first, second)
        self.assertEqual(first.instance.calls, ["on_load"])

        manager.enable_plugin("demo")
        manager.enable_plugin("demo")
        calls = first.instance.calls
        self.assertEqual(calls.count("on_enable"), 1)

        manager.disable_plugin("demo")
        manager.disable_plugin("demo")
        self.assertEqual(calls.count("on_disable"), 1)
        self.assertEqual(first.status, STATUS_DISABLED)

        manager.unload_plugin("demo")
        manager.unload_plugin("demo")
        self.assertEqual(calls.count("on_unload"), 1)
        self.assertEqual(first.status, STATUS_DISCOVERED)
        self.assertIsNone(first.instance)

    def test_unknown_plugin_id_is_a_key_error(self) -> None:
        manager = self.make_manager()
        manager.discover()
        for method_name in ("load_plugin", "enable_plugin", "disable_plugin", "unload_plugin"):
            with self.subTest(method=method_name):
                with self.assertRaises(KeyError):
                    getattr(manager, method_name)("nope")

    def test_enable_all_saved_replays_state_and_skips_missing_ids(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "alpha")
        self.write_plugin(builtin, "beta")
        self.write_plugin(builtin, "gamma")
        store = PluginStateStore(self.tmp / "state" / STATE_FILE_NAME)
        store.set_enabled("alpha", True)
        store.set_enabled("beta", False)
        store.set_enabled("gamma", True)
        store.set_enabled("not-installed", True)

        manager = self.make_manager(state_store=store)
        # no explicit discover() needed: enable_all_saved() scans first
        enabled = manager.enable_all_saved()
        self.assertEqual([r.plugin_id for r in enabled], ["alpha", "gamma"])
        self.assertEqual(manager.get_record("alpha").status, STATUS_ENABLED)
        self.assertEqual(manager.get_record("gamma").status, STATUS_ENABLED)
        self.assertTrue(manager.get_record("alpha").enabled)
        self.assertEqual(manager.get_record("beta").status, STATUS_DISCOVERED)
        self.assertFalse(manager.get_record("beta").enabled)
        self.assertNotIn("not-installed", manager.records)
        self.assertTrue(store.is_enabled("not-installed"), "a missing plugin's saved state is left alone")

        # "restart": a new manager with the same state file enables the same plugins
        manager2 = self.make_manager(state_store=PluginStateStore(self.tmp / "state" / STATE_FILE_NAME))
        enabled2 = manager2.enable_all_saved()
        self.assertEqual([r.plugin_id for r in enabled2], ["alpha", "gamma"])
        self.assertNotEqual(manager2.get_record("alpha").instance, manager.get_record("alpha").instance)
        self.assertEqual(manager2.get_record("alpha").instance.calls, ["on_load", "on_enable"])

    def test_enable_all_saved_with_empty_state_enables_nothing(self) -> None:
        self.write_plugin(self.tmp / "builtin", "alpha")
        manager = self.make_manager()
        self.assertEqual(manager.enable_all_saved(), [])
        self.assertEqual(manager.get_record("alpha").status, STATUS_DISCOVERED)

    def test_incompatible_manifest_is_an_error_but_other_plugins_still_work(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "legacy", min_app_version="9.0.0")
        self.write_plugin(builtin, "current", min_app_version="1.0.0")
        manager = self.make_manager(app_version="1.0.1")
        manager.discover()
        legacy = manager.load_plugin("legacy")
        self.assertEqual(legacy.status, STATUS_ERROR)
        self.assertIn("[compatibility]", legacy.error)
        self.assertIn("9.0.0", legacy.error)
        self.assertIn("1.0.1", legacy.error)
        self.assertIsNone(legacy.instance)
        self.assertFalse(legacy.enabled)
        self.assertEqual([n for n in sys.modules if n.startswith("_minireader_plugin_legacy_")], [])

        current = manager.load_plugin("current")
        self.assertEqual(current.status, STATUS_LOADED)
        self.assertEqual(manager.enable_plugin("current").status, STATUS_ENABLED)
        # enabling an incompatible plugin must not escape either
        self.assertEqual(manager.enable_plugin("legacy").status, STATUS_ERROR)
        self.assertFalse(manager.state_store.is_enabled("legacy"))
        # with a new enough host version the very same plugin loads fine
        newer = self.make_manager(app_version="9.0.0")
        newer.discover()
        self.assertEqual(newer.load_plugin("legacy").status, STATUS_LOADED)

    def test_state_store_write_failure_is_only_a_warning(self) -> None:
        self.write_plugin(self.tmp / "builtin", "demo")
        store = PluginStateStore(self.tmp / "blocked" / STATE_FILE_NAME)
        store.path.mkdir(parents=True)  # a directory where the state file should go
        manager = self.make_manager(state_store=store)
        manager.discover()
        record = manager.enable_plugin("demo")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertTrue(record.enabled)
        self.assertTrue(any("persist" in w.lower() for w in manager.warnings), manager.warnings)
        record = manager.disable_plugin("demo")
        self.assertEqual(record.status, STATUS_DISABLED)
        self.assertFalse(record.enabled)

    # -- failures in each lifecycle stage ---------------------------------
    def test_import_errors_are_isolated_per_plugin(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "a_ok")
        self.write_plugin(builtin, "b_import_error", source="raise RuntimeError('import boom')\n")
        self.write_plugin(builtin, "c_exit", source="raise SystemExit('exit boom')\n")
        self.write_plugin(builtin, "d_ok")
        manager = self.make_manager()
        manager.discover()

        boom = manager.load_plugin("b_import_error")
        self.assertEqual(boom.status, STATUS_ERROR)
        self.assertIn("[load]", boom.error)
        self.assertIn("import boom", boom.error)
        self.assertIsNone(boom.instance)
        self.assertIsNone(boom.context)
        self.assertFalse(boom.enabled)

        exit_record = manager.load_plugin("c_exit")  # SystemExit must not kill the host
        self.assertEqual(exit_record.status, STATUS_ERROR)
        self.assertIn("exit boom", exit_record.error)

        self.assertEqual(manager.load_plugin("a_ok").status, STATUS_LOADED)
        self.assertEqual(manager.enable_plugin("d_ok").status, STATUS_ENABLED)
        self.assertEqual(manager.get_record("a_ok").status, STATUS_LOADED)
        self.assertEqual(manager.get_record("d_ok").status, STATUS_ENABLED)
        # no half-imported synthetic modules remain for the failed plugins
        self.assertEqual([n for n in sys.modules if n.startswith("_minireader_plugin_b_import_error_")], [])
        self.assertEqual([n for n in sys.modules if n.startswith("_minireader_plugin_c_exit_")], [])

    def test_entry_point_failures_are_isolated(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "good", min_app_version="1.0.0")
        self.write_plugin(builtin, "no_module", source=None, entry="missing_mod:create_plugin")
        self.write_plugin(
            builtin, "no_attr", entry="plugin:nope",
            source="from minireader.plugins.base import PluginBase\ndef create_plugin():\n    return PluginBase()\n",
        )
        self.write_plugin(
            builtin, "not_callable", entry="plugin:create_plugin",
            source="create_plugin = 42\n",
        )
        self.write_plugin(
            builtin, "factory_raises", entry="plugin:create_plugin",
            source="def create_plugin():\n    raise RuntimeError('factory boom')\n",
        )
        self.write_plugin(
            builtin, "bad_return", entry="plugin:create_plugin",
            source="def create_plugin():\n    return object()\n",
        )
        self.write_plugin(
            builtin, "returns_none", entry="plugin:create_plugin",
            source="def create_plugin():\n    return None\n",
        )
        manager = self.make_manager()
        manager.discover()

        expected = {
            "no_module": "missing_mod",
            "no_attr": "nope",
            "not_callable": "not callable",
            "factory_raises": "factory boom",
            "bad_return": "on_load",
            "returns_none": "on_load",
        }
        for plugin_id, needle in expected.items():
            with self.subTest(plugin_id=plugin_id):
                record = manager.load_plugin(plugin_id)
                self.assertEqual(record.status, STATUS_ERROR)
                self.assertTrue(record.error.startswith("[load]"), record.error)
                self.assertIn(needle, record.error)
                self.assertIsNone(record.instance)
                self.assertIsNone(record.context)
        self.assertEqual(manager.load_plugin("good").status, STATUS_LOADED)
        self.assertEqual(manager.enable_plugin("good").status, STATUS_ENABLED)

    def test_on_load_error_rolls_back_entries_and_does_not_block_others(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "good", source=ENTRY_SOURCE)
        self.write_plugin(builtin, "bad_load", source=BAD_LOAD_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.state_store.set_enabled("good", True)
        manager.state_store.set_enabled("bad_load", True)

        enabled = manager.enable_all_saved()
        self.assertEqual([r.plugin_id for r in enabled], ["good"])
        bad = manager.get_record("bad_load")
        self.assertEqual(bad.status, STATUS_ERROR)
        self.assertIn("[on_load]", bad.error)
        self.assertIn("load boom", bad.error)
        self.assertIsNone(bad.instance)
        self.assertIsNone(bad.context)
        self.assertFalse(bad.enabled)
        # the entries/theme callback registered before the raise were never published
        self.assertEqual([s.entry_id for s in active], ["hello", "add"])
        self.assertTrue(all(s.plugin_id == "good" for s in active))
        self.assertTrue(all(p != "bad_load" for _, p, _ in events))
        self.assertEqual(manager.get_entries("bad_load"), [])
        # the good plugin is active and working
        self.assertEqual(manager.get_record("good").status, STATUS_ENABLED)
        hello = [s for s in active if s.entry_id == "hello"][0]
        self.assertEqual(hello.callback("Ada"), "hi Ada")
        # the saved preference is not silently rewritten by a failure
        self.assertTrue(manager.state_store.is_enabled("bad_load"))
        # retrying the load reports the same failure instead of raising
        self.assertEqual(manager.load_plugin("bad_load").status, STATUS_ERROR)

    def test_on_enable_error_rolls_back_and_keeps_other_plugins_running(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "good", source=ENTRY_SOURCE)
        self.write_plugin(builtin, "bad_enable", source=BAD_ENABLE_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.state_store.set_enabled("good", True)
        manager.state_store.set_enabled("bad_enable", True)

        enabled = manager.enable_all_saved()
        self.assertEqual([r.plugin_id for r in enabled], ["good"])
        bad = manager.get_record("bad_enable")
        self.assertEqual(bad.status, STATUS_ERROR)
        self.assertIn("[on_enable]", bad.error)
        self.assertIn("enable boom", bad.error)
        self.assertIsNone(bad.instance)
        self.assertIsNone(bad.context)
        self.assertFalse(bad.enabled)
        # neither the on_load entry ("pre") nor the on_enable one ("late") leaked
        self.assertEqual([s.entry_id for s in active], ["hello", "add"])
        self.assertTrue(all(s.plugin_id == "good" for s in active))
        self.assertFalse(any(p == "bad_enable" for _, p, _ in events))
        self.assertEqual(manager.get_entries("bad_enable"), [])
        # the saved preference stays True so the next launch retries
        self.assertTrue(manager.state_store.is_enabled("bad_enable"))

        good = manager.get_record("good")
        self.assertEqual(good.status, STATUS_ENABLED)
        self.assertEqual(good.instance.calls, [])
        hello = [s for s in active if s.entry_id == "hello"][0]
        self.assertEqual(hello.callback("Bob"), "hi Bob")

    def test_on_disable_error_marks_error_cleans_up_and_spares_other_plugins(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "bad_disable", source=BAD_DISABLE_SOURCE)
        self.write_plugin(builtin, "good", source=ENTRY_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.state_store.set_enabled("bad_disable", True)
        manager.state_store.set_enabled("good", True)
        manager.enable_all_saved()
        self.assertEqual(sorted(s.entry_id for s in active), ["add", "bad", "hello"])
        bad = manager.get_record("bad_disable")
        bad_instance = bad.instance

        record = manager.disable_plugin("bad_disable")  # must not raise
        self.assertEqual(record.status, STATUS_ERROR)
        self.assertIn("[on_disable]", record.error)
        self.assertIn("disable boom", record.error)
        self.assertIsNone(record.instance)
        self.assertIsNone(record.context)
        self.assertFalse(record.enabled)
        self.assertEqual(bad_instance.calls, ["on_enable", "on_disable", "on_unload"])
        # its entry was taken off the host, the other plugin's entries remain
        self.assertEqual(sorted(s.entry_id for s in active), ["add", "hello"])
        self.assertNotIn("bad_disable", [p for _, p, _ in events if _ == "register"])
        self.assertIn(("unregister", "bad_disable", "bad"), events)
        self.assertFalse(manager.state_store.is_enabled("bad_disable"))

        # the other plugin still works and can be disabled normally
        hello = [s for s in active if s.entry_id == "hello"][0]
        self.assertEqual(hello.callback("Cy"), "hi Cy")
        self.assertEqual(manager.disable_plugin("good").status, STATUS_DISABLED)
        self.assertEqual(active, [])

    def test_on_unload_error_still_cleans_up_and_spares_other_plugins(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "bad_unload", source=BAD_UNLOAD_SOURCE)
        self.write_plugin(builtin, "good", source=ENTRY_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.discover()
        manager.enable_plugin("bad_unload")
        manager.enable_plugin("good")
        self.assertEqual(sorted(s.entry_id for s in active), ["add", "bad", "hello"])
        bad = manager.get_record("bad_unload")
        bad_instance = bad.instance

        record = manager.unload_plugin("bad_unload")  # must not raise
        self.assertEqual(record.status, STATUS_ERROR)
        self.assertIn("[on_unload]", record.error)
        self.assertIn("unload boom", record.error)
        self.assertIsNone(record.instance)
        self.assertIsNone(record.context)
        self.assertFalse(record.enabled)
        self.assertIn("on_unload", bad_instance.calls)
        self.assertEqual(sorted(s.entry_id for s in active), ["add", "hello"])
        self.assertIn(("unregister", "bad_unload", "bad"), events)
        self.assertFalse(manager.state_store.is_enabled("bad_unload"))
        self.assertEqual([n for n in sys.modules if n.startswith("_minireader_plugin_bad_unload_")], [])
        # the good plugin is unaffected
        self.assertEqual(manager.get_record("good").status, STATUS_ENABLED)
        hello = [s for s in active if s.entry_id == "hello"][0]
        self.assertEqual(hello.callback("Di"), "hi Di")

    def test_disable_after_error_keeps_error_status_but_persists_off(self) -> None:
        self.write_plugin(self.tmp / "builtin", "bad_load", source=BAD_LOAD_SOURCE)
        manager = self.make_manager()
        manager.discover()
        manager.state_store.set_enabled("bad_load", True)
        manager.enable_plugin("bad_load")
        self.assertEqual(manager.get_record("bad_load").status, STATUS_ERROR)
        manager.discover()  # makes the manager usable standalone in this test as well
        record = manager.disable_plugin("bad_load")
        self.assertEqual(record.status, STATUS_ERROR, "the error stays visible for diagnostics")
        self.assertIn("load boom", record.error)
        self.assertFalse(record.enabled)
        self.assertFalse(manager.state_store.is_enabled("bad_load"))
        # unload clears the error and returns the record to plain "discovered"
        record = manager.unload_plugin("bad_load")
        self.assertEqual(record.status, STATUS_DISCOVERED)
        self.assertEqual(record.error, "")

    def test_failed_load_can_be_retried_and_recovered(self) -> None:
        source = """\
        from pathlib import Path
        from minireader.plugins.base import PluginBase

        class Flaky(PluginBase):
            def on_load(self, ctx):
                super().on_load(ctx)
                if Path(__file__).with_name("broken.flag").exists():
                    raise RuntimeError("load boom")
                ctx.register_entry("recovered", "Recovered", "", lambda: "ok")

        def create_plugin():
            return Flaky()
        """
        plugin_dir = self.write_plugin(self.tmp / "builtin", "flaky", source=source)
        flag = plugin_dir / "broken.flag"
        flag.write_text("broken", encoding="utf-8")
        manager, active, _ = self.make_recording_manager()
        manager.discover()
        self.assertEqual(manager.load_plugin("flaky").status, STATUS_ERROR)
        flag.unlink()
        record = manager.load_plugin("flaky")
        self.assertEqual(record.status, STATUS_LOADED)
        self.assertEqual(record.error, "")
        record = manager.enable_plugin("flaky")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertEqual([s.entry_id for s in active], ["recovered"])
        self.assertEqual(active[0].callback(), "ok")


# ---------------------------------------------------------------------------
# entries, theme subscriptions, host callbacks, per-plugin config
# ---------------------------------------------------------------------------

class ManagerRegistrationTests(PluginTestBase):
    def test_entries_published_on_enable_removed_on_disable_restored_on_enable(self) -> None:
        self.write_plugin(self.tmp / "builtin", "entries", source=ENTRY_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.discover()
        record = manager.load_plugin("entries")
        self.assertEqual(record.status, STATUS_LOADED)
        self.assertEqual(active, [], "a loaded-but-not-enabled plugin publishes no entries")
        self.assertEqual(manager.get_entries(), [])
        self.assertEqual(events, [])

        record = manager.enable_plugin("entries")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertEqual([s.entry_id for s in active], ["hello", "add"])
        self.assertEqual(
            [(kind, entry_id) for kind, _, entry_id in events],
            [("register", "hello"), ("register", "add")],
        )
        hello, add = active
        self.assertIsInstance(hello, PluginEntrySpec)
        self.assertEqual(hello.entry_id, "hello")
        self.assertEqual(hello.label, "Say hello")
        self.assertEqual(hello.tooltip, "tooltip text")
        self.assertEqual(hello.plugin_id, "entries")
        self.assertTrue(callable(hello.callback))
        self.assertEqual(hello.callback("bob"), "hi bob")
        self.assertEqual(record.instance.calls, [("hello", "bob")])
        self.assertEqual(add.label, "Add")
        self.assertEqual(add.tooltip, "")
        self.assertEqual(add.callback(2, 3), 5)
        self.assertEqual([s.entry_id for s in manager.get_entries("entries")], ["hello", "add"])
        self.assertEqual(manager.get_entries("nope"), [])

        record = manager.disable_plugin("entries")
        self.assertEqual(record.status, STATUS_DISABLED)
        self.assertEqual(active, [])
        self.assertEqual(manager.get_entries(), [])
        self.assertEqual(
            sorted((kind, entry_id) for kind, _, entry_id in events if kind == "unregister"),
            [("unregister", "add"), ("unregister", "hello")],
        )
        # a stale host reference to the old entry is inert after disable
        calls_before = list(record.instance.calls)
        self.assertIsNone(hello.callback("stale"))
        self.assertEqual(record.instance.calls, calls_before)

        record = manager.enable_plugin("entries")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertEqual([s.entry_id for s in active], ["hello", "add"])
        self.assertEqual(len([e for e in events if e[0] == "register"]), 4)
        self.assertEqual(active[0].callback("eve"), "hi eve")
        self.assertEqual(manager.get_entries()[0].callback("eve"), "hi eve")

        record = manager.unload_plugin("entries")
        self.assertEqual(record.status, STATUS_DISCOVERED)
        self.assertEqual(active, [])
        self.assertEqual(manager.get_entries(), [])
        self.assertEqual(manager.get_entries("entries"), [])

    def test_entries_can_be_registered_replaced_and_removed_while_enabled(self) -> None:
        self.write_plugin(self.tmp / "builtin", "dynamic", source=DYNAMIC_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.discover()
        record = manager.load_plugin("dynamic")
        self.assertEqual(active, [])
        record = manager.enable_plugin("dynamic")
        self.assertEqual(record.status, STATUS_ENABLED)
        self.assertEqual([(s.entry_id, s.label) for s in active], [("dynamic", "First label")])
        self.assertEqual(active[0].callback(), "first")

        # replacing an entry takes the old one down and publishes the new one
        record.instance.replace()
        self.assertEqual([(s.entry_id, s.label, s.tooltip) for s in active], [("dynamic", "Second label", "new tooltip")])
        self.assertEqual(active[0].callback(), "second")
        self.assertEqual(manager.get_entries("dynamic")[0].callback(), "second")
        self.assertEqual(
            [(kind, entry_id) for kind, _, entry_id in events],
            [
                ("register", "dynamic"),
                ("unregister", "dynamic"),
                ("register", "dynamic"),
            ],
        )

        # unregister_entries() removes every active entry immediately
        record.instance.drop_all()
        self.assertEqual(active, [])
        self.assertEqual(manager.get_entries(), [])
        self.assertEqual(events[-1], ("unregister", "dynamic", "dynamic"))

        # a plugin may register again while enabled: it is published at once
        record.instance.reinstall()
        self.assertEqual([s.entry_id for s in active], ["fresh"])
        self.assertEqual(active[0].callback(), "second")

        record = manager.disable_plugin("dynamic")
        self.assertEqual(active, [])
        self.assertEqual(manager.get_entries(), [])

    def test_invalid_entry_registration_fails_only_that_plugin(self) -> None:
        bad_source = """\
        from minireader.plugins.base import PluginBase

        class BadEntry(PluginBase):
            def on_load(self, ctx):
                super().on_load(ctx)
                ctx.register_entry("ok", "OK", "", lambda: 1)
                ctx.register_entry("", "Missing id", "", lambda: 1)

        def create_plugin():
            return BadEntry()
        """
        self.write_plugin(self.tmp / "builtin", "bad_entry", source=bad_source)
        self.write_plugin(self.tmp / "builtin", "good", source=ENTRY_SOURCE)
        manager, active, _ = self.make_recording_manager()
        manager.discover()
        record = manager.load_plugin("bad_entry")
        self.assertEqual(record.status, STATUS_ERROR)
        self.assertIn("[on_load]", record.error)
        self.assertIn("entry_id", record.error)
        self.assertIsNone(record.instance)
        self.assertEqual(active, [])
        self.assertEqual(manager.get_entries(), [])
        self.assertEqual(manager.enable_plugin("good").status, STATUS_ENABLED)
        self.assertEqual([s.entry_id for s in active], ["hello", "add"])

    def test_entry_callback_exception_is_isolated_and_plugin_can_be_retried(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "good", source=ENTRY_SOURCE)
        self.write_plugin(builtin, "bad_cb", source=BAD_CALLBACK_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.state_store.set_enabled("good", True)
        manager.state_store.set_enabled("bad_cb", True)
        enabled = manager.enable_all_saved()
        self.assertEqual(sorted(r.plugin_id for r in enabled), ["bad_cb", "good"])
        self.assertEqual(sorted(s.entry_id for s in active), ["add", "explode", "hello"])

        explode = manager.get_entries("bad_cb")[0]
        self.assertIsNone(explode.callback(), "an exception must not escape into the UI loop")
        bad = manager.get_record("bad_cb")
        self.assertEqual(bad.status, STATUS_ERROR)
        self.assertIn("[entry callback]", bad.error)
        self.assertIn("callback boom", bad.error)
        self.assertIsNone(bad.instance)
        self.assertIsNone(bad.context)
        self.assertFalse(bad.enabled)
        self.assertEqual(sorted(s.entry_id for s in active), ["add", "hello"])
        self.assertIn(("unregister", "bad_cb", "explode"), events)
        self.assertEqual(manager.get_entries("bad_cb"), [])
        self.assertIsNone(explode.callback(), "the stale entry stays inert")

        # the other plugin is untouched and still works
        good = manager.get_record("good")
        self.assertEqual(good.status, STATUS_ENABLED)
        hello = [s for s in active if s.entry_id == "hello"][0]
        self.assertEqual(hello.callback("Fay"), "hi Fay")

        # saved preference is kept on a runtime failure; enabling retries cleanly
        self.assertTrue(manager.state_store.is_enabled("bad_cb"))
        bad = manager.enable_plugin("bad_cb")
        self.assertEqual(bad.status, STATUS_ENABLED)
        self.assertEqual(bad.error, "")
        self.assertEqual([s.entry_id for s in manager.get_entries("bad_cb")], ["explode"])

    # -- theme ------------------------------------------------------------
    def test_theme_subscriptions_follow_enabled_state(self) -> None:
        self.write_plugin(self.tmp / "builtin", "themer", source=THEME_SOURCE)
        manager = self.make_manager()
        self.assertEqual(manager.current_theme(), "dark")
        manager.discover()
        record = manager.load_plugin("themer")
        instance = record.instance
        self.assertEqual(instance.seen_current, ["dark"])
        self.assertEqual(manager.enable_plugin("themer").status, STATUS_ENABLED)
        self.assertEqual(instance.themes, [])
        self.assertEqual(record.enabled, True)

        manager.set_theme("light")
        self.assertEqual(instance.themes, ["light"])
        self.assertEqual(manager.current_theme(), "light")
        self.assertEqual(instance.context.current_theme(), "light")
        manager.notify_theme_changed()  # no argument -> re-read current_theme()
        self.assertEqual(instance.themes, ["light", "light"])

        manager.disable_plugin("themer")
        manager.set_theme("dark")
        self.assertEqual(instance.themes, ["light", "light"], "disabled plugins get no theme events")

        manager.enable_plugin("themer")
        manager.notify_theme_changed("sepia")
        self.assertEqual(instance.themes, ["light", "light", "sepia"])

        manager.unload_plugin("themer")
        manager.notify_theme_changed("light")
        self.assertEqual(instance.themes, ["light", "light", "sepia"], "unloaded plugins are forgotten")
        self.assertEqual(manager.current_theme(), "light")

    def test_host_current_theme_callback_is_used(self) -> None:
        self.write_plugin(self.tmp / "builtin", "themer", source=THEME_SOURCE)
        holder = {"theme": "solarized"}
        manager = self.make_manager(current_theme_cb=lambda: holder["theme"])
        manager.discover()
        record = manager.load_plugin("themer")
        instance = record.instance
        self.assertEqual(instance.seen_current, ["solarized"])
        self.assertEqual(manager.current_theme(), "solarized")
        manager.enable_plugin("themer")
        manager.notify_theme_changed()  # no arg -> asks the host
        holder["theme"] = "midnight"
        manager.notify_theme_changed()
        self.assertEqual(instance.themes, ["solarized", "midnight"])
        self.assertEqual(instance.context.current_theme(), "midnight")

    def test_theme_callback_exception_is_isolated(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(builtin, "bad_theme", source=BAD_THEME_SOURCE)
        self.write_plugin(builtin, "good_theme", source=THEME_SOURCE)
        manager, active, events = self.make_recording_manager()
        manager.discover()
        manager.enable_plugin("bad_theme")
        manager.enable_plugin("good_theme")
        self.assertEqual([s.entry_id for s in active], ["badtheme"])
        bad_instance = manager.get_record("bad_theme").instance

        manager.notify_theme_changed("light")  # must not raise
        bad = manager.get_record("bad_theme")
        self.assertEqual(bad.status, STATUS_ERROR)
        self.assertIn("[theme callback]", bad.error)
        self.assertIn("theme boom", bad.error)
        self.assertIsNone(bad.instance)
        self.assertIsNone(bad.context)
        self.assertFalse(bad.enabled)
        self.assertEqual(active, [], "the failed plugin's entry was cleaned up")
        self.assertIn(("unregister", "bad_theme", "badtheme"), events)
        self.assertEqual(bad_instance.context.plugin_id, "bad_theme")

        good = manager.get_record("good_theme")
        self.assertEqual(good.status, STATUS_ENABLED)
        self.assertEqual(good.instance.themes, ["light"])
        manager.notify_theme_changed("dark")
        self.assertEqual(good.instance.themes, ["light", "dark"])
        self.assertEqual([s.entry_id for s in active], [])

    def test_theme_callback_subscribed_in_on_enable_works(self) -> None:
        source = """\
        from minireader.plugins.base import PluginBase

        class LateTheme(PluginBase):
            def __init__(self):
                super().__init__()
                self.themes = []

            def on_enable(self):
                self.context.on_theme_changed(self.on_theme)

            def on_theme(self, theme):
                self.themes.append(theme)

        def create_plugin():
            return LateTheme()
        """
        self.write_plugin(self.tmp / "builtin", "late", source=source)
        manager = self.make_manager()
        manager.discover()
        manager.enable_plugin("late")
        instance = manager.get_record("late").instance
        manager.notify_theme_changed("light")
        self.assertEqual(instance.themes, ["light"])
        manager.disable_plugin("late")
        manager.notify_theme_changed("dark")
        self.assertEqual(instance.themes, ["light"])

    # -- host capabilities -----------------------------------------------
    def test_open_book_and_show_message_are_routed_through_host_callbacks(self) -> None:
        self.write_plugin(self.tmp / "builtin", "hostcall", source=HOSTCALL_SOURCE)
        books: list = []
        messages: list = []
        manager = self.make_manager(
            open_book_cb=books.append,
            show_message_cb=lambda title, message, level="info": messages.append((title, message, level)),
        )
        manager.discover()
        record = manager.enable_plugin("hostcall")
        self.assertEqual(record.status, STATUS_ENABLED)
        by_id = {s.entry_id: s for s in manager.get_entries("hostcall")}
        self.assertEqual(sorted(by_id), ["info", "open", "warn"])
        token = object()
        self.assertEqual(by_id["open"].callback(token), "opened")
        self.assertEqual(books, [token])
        self.assertIsNone(by_id["info"].callback())
        self.assertIsNone(by_id["warn"].callback())
        self.assertEqual(messages, [("Title", "Message", "info"), ("Careful", "Something", "warning")])

    def test_host_callbacks_are_optional(self) -> None:
        self.write_plugin(self.tmp / "builtin", "hostcall", source=HOSTCALL_SOURCE)
        manager = self.make_manager()
        manager.discover()
        record = manager.enable_plugin("hostcall")
        self.assertEqual(record.status, STATUS_ENABLED)
        by_id = {s.entry_id: s for s in manager.get_entries("hostcall")}
        self.assertEqual(by_id["open"].callback(object()), "opened")
        self.assertIsNone(by_id["info"].callback())
        self.assertIsNone(by_id["warn"].callback())
        self.assertEqual(manager.current_theme(), "dark")

    def test_host_callback_failures_are_warned_not_blamed_on_plugins(self) -> None:
        self.write_plugin(self.tmp / "builtin", "entries", source=ENTRY_SOURCE)

        def broken_register(spec):
            raise RuntimeError("ui registry unavailable")

        manager = self.make_manager(register_entry_cb=broken_register)
        manager.discover()
        record = manager.enable_plugin("entries")
        self.assertEqual(record.status, STATUS_ENABLED, "a host UI failure is not the plugin's error")
        self.assertTrue(any("host callback" in w for w in manager.warnings))
        self.assertEqual([s.entry_id for s in manager.get_entries("entries")], ["hello", "add"])
        # entries still work even though the UI notification failed
        self.assertEqual(manager.get_entries("entries")[0].callback("Gus"), "hi Gus")

    # -- per-plugin config / data through the context ---------------------
    def test_plugin_context_config_and_data_dir_are_persistent_per_plugin(self) -> None:
        self.write_plugin(self.tmp / "builtin", "cfg", source=CONFIG_SOURCE)
        manager = self.make_manager()
        manager.discover()
        record = manager.enable_plugin("cfg")
        instance = record.instance
        expected_dir = self.tmp / "state" / "plugin_data" / "cfg"
        self.assertEqual(instance.data_dir, str(expected_dir))
        self.assertTrue(expected_dir.is_dir())
        self.assertEqual(instance.config, {})
        payload = {"answer": 42, "中文": ["值"], "nested": {"flag": True}}
        self.assertEqual(instance.store(payload), (True, ""))
        self.assertEqual(instance.config, payload)
        config_file = expected_dir / CONFIG_FILE_NAME
        self.assertTrue(config_file.is_file())
        self.assertEqual(json.loads(config_file.read_text(encoding="utf-8")), payload)

        # A second manager (new process simulation) reads the same config back.
        second = self.make_manager()
        enabled = second.enable_all_saved()
        self.assertEqual([r.plugin_id for r in enabled], ["cfg"])
        self.assertEqual(enabled[0].instance.config, payload)
        self.assertEqual(enabled[0].instance.data_dir, str(expected_dir))

    def test_context_register_entry_is_ignored_or_rejected_after_unload(self) -> None:
        self.write_plugin(self.tmp / "builtin", "entries", source=ENTRY_SOURCE)
        manager, active, _ = self.make_recording_manager()
        manager.discover()
        record = manager.enable_plugin("entries")
        ctx = record.context
        manager.unload_plugin("entries")
        self.assertEqual(active, [])
        with self.assertRaises(RuntimeError):
            ctx.register_entry("after", "After unload", "", lambda: None)
        with self.assertRaises(RuntimeError):
            ctx.on_theme_changed(lambda theme: None)
        self.assertEqual(manager.get_entries("entries"), [])
        self.assertEqual(active, [])


# ---------------------------------------------------------------------------
# dynamic import isolation
# ---------------------------------------------------------------------------

class ManagerImportIsolationTests(PluginTestBase):
    ENTRY_USES_HELPER = """\
    from minireader.plugins.base import PluginBase
    from .helper import VALUE, make_value

    class IsolatedPlugin(PluginBase):
        def on_load(self, ctx):
            super().on_load(ctx)
            self.value = VALUE
            self.made = make_value()

    def create_plugin():
        return IsolatedPlugin()
    """

    def test_plugins_can_share_plugin_and_helper_module_names(self) -> None:
        builtin = self.tmp / "builtin"
        one = self.write_plugin(
            builtin, "iso_one", source=self.ENTRY_USES_HELPER,
            extra_files={"helper.py": "VALUE = 'one'\ndef make_value():\n    return 'made-' + VALUE\n"},
        )
        two = self.write_plugin(
            builtin, "iso_two", source=self.ENTRY_USES_HELPER,
            extra_files={"helper.py": "VALUE = 'two'\ndef make_value():\n    return 'made-' + VALUE\n"},
        )
        plain_plugin_before = sys.modules.get("plugin")
        plain_helper_before = sys.modules.get("helper")
        manager = self.make_manager()
        manager.discover()
        first = manager.enable_plugin("iso_one")
        second = manager.enable_plugin("iso_two")
        self.assertEqual(first.status, STATUS_ENABLED)
        self.assertEqual(second.status, STATUS_ENABLED)
        self.assertEqual((first.instance.value, first.instance.made), ("one", "made-one"))
        self.assertEqual((second.instance.value, second.instance.made), ("two", "made-two"))
        first_module = type(first.instance).__module__
        second_module = type(second.instance).__module__
        self.assertNotEqual(first_module, second_module)
        self.assertTrue(first_module.startswith("_minireader_plugin_iso_one_"), first_module)
        self.assertTrue(second_module.startswith("_minireader_plugin_iso_two_"), second_module)
        self.assertTrue(first_module.endswith(".plugin"))
        self.assertEqual(sys.modules.get("plugin"), plain_plugin_before, "no top-level 'plugin' module is created")
        self.assertEqual(sys.modules.get("helper"), plain_helper_before, "no top-level 'helper' module is created")
        for directory in (one, two):
            self.assertNotIn(str(directory.resolve()), sys.path)
            self.assertNotIn(str(directory), sys.path)
        # each plugin's helper lives in its own synthetic namespace
        self.assertIn(first_module.rsplit(".", 1)[0] + ".helper", sys.modules)
        self.assertIn(second_module.rsplit(".", 1)[0] + ".helper", sys.modules)

    def test_dotted_entry_and_package_entry_both_load(self) -> None:
        builtin = self.tmp / "builtin"
        self.write_plugin(
            builtin, "pkgdemo", entry="pkg.plugin:create_plugin",
            source="""\
            from minireader.plugins.base import PluginBase
            from .util import NUMBER

            class PackageEntry(PluginBase):
                def on_load(self, ctx):
                    super().on_load(ctx)
                    self.number = NUMBER

            def create_plugin():
                return PackageEntry()
            """,
            source_name="pkg/plugin.py",
            extra_files={"pkg/__init__.py": "PACKAGE_MARK = 'pkg-init'\n", "pkg/util.py": "NUMBER = 42\n"},
        )
        self.write_plugin(
            builtin, "pkginit",
            source="""\
            from minireader.plugins.base import PluginBase
            from .util import NUMBER

            class InitPackageEntry(PluginBase):
                def on_load(self, ctx):
                    super().on_load(ctx)
                    self.number = NUMBER

            def create_plugin():
                return InitPackageEntry()
            """,
            source_name="plugin/__init__.py",
            extra_files={"plugin/util.py": "NUMBER = 7\n"},
        )
        manager = self.make_manager()
        manager.discover()
        dotted = manager.load_plugin("pkgdemo")
        self.assertEqual(dotted.status, STATUS_LOADED, dotted.error)
        self.assertEqual(dotted.instance.number, 42)
        module_name = type(dotted.instance).__module__
        self.assertTrue(module_name.endswith(".pkg.plugin"), module_name)
        self.assertIn(module_name.rsplit(".", 1)[0] + ".util", sys.modules)

        packaged = manager.load_plugin("pkginit")
        self.assertEqual(packaged.status, STATUS_LOADED, packaged.error)
        self.assertEqual(packaged.instance.number, 7)
        self.assertTrue(type(packaged.instance).__module__.endswith(".plugin"))

    def test_unload_purges_modules_and_reloads_updated_files(self) -> None:
        plugin_dir = self.write_plugin(
            self.tmp / "builtin", "fresh", source=FRESH_SOURCE,
            extra_files={"helper.py": "VALUE = 1\n"},
        )
        manager = self.make_manager()
        manager.discover()
        first = manager.enable_plugin("fresh")
        self.assertEqual(first.status, STATUS_ENABLED)
        first_instance = first.instance
        self.assertEqual(first_instance.value, 1)
        namespace = type(first_instance).__module__.rsplit(".", 1)[0]
        self.assertIn(namespace + ".plugin", sys.modules)
        self.assertIn(namespace + ".helper", sys.modules)

        manager.unload_plugin("fresh")
        self.assertEqual(
            [name for name in sys.modules if name == namespace or name.startswith(namespace + ".")],
            [],
        )
        # change the code on disk, load again: fresh module objects are executed
        (plugin_dir / "helper.py").write_text("VALUE = 2\n", encoding="utf-8")
        second = manager.load_plugin("fresh")
        self.assertEqual(second.status, STATUS_LOADED, second.error)
        self.assertEqual(second.instance.value, 2)
        new_namespace = type(second.instance).__module__.rsplit(".", 1)[0]
        self.assertNotEqual(new_namespace, namespace)
        self.assertNotEqual(type(second.instance), type(first_instance))

    def test_plugin_dir_is_not_added_to_sys_path_for_absolute_imports(self) -> None:
        source = """\
        import mr_plugin_local_only_helper
        from minireader.plugins.base import PluginBase
        def create_plugin():
            return PluginBase()
        """
        directory = self.write_plugin(
            self.tmp / "builtin", "absimp", source=source,
            extra_files={"mr_plugin_local_only_helper.py": "VALUE = 1\n"},
        )
        sys.path_before = list(sys.path)
        manager = self.make_manager()
        manager.discover()
        record = manager.load_plugin("absimp")
        self.assertEqual(record.status, STATUS_ERROR)
        self.assertIn("[load]", record.error)
        self.assertIn("mr_plugin_local_only_helper", record.error)
        self.assertEqual(sys.path, sys.path_before)
        self.assertNotIn(str(directory.resolve()), sys.path)
        self.assertNotIn("mr_plugin_local_only_helper", sys.modules)
        self.assertEqual([n for n in sys.modules if n.startswith("_minireader_plugin_absimp_")], [])

    def test_entries_cannot_escape_the_plugin_directory(self) -> None:
        builtin = self.tmp / "builtin"
        builtin.mkdir(parents=True, exist_ok=True)
        # A module that exists only outside the plugin directory (its parent).
        (builtin / "outside.py").write_text(
            "raise RuntimeError('the outside module must never be imported')\n", encoding="utf-8"
        )
        self.write_plugin(builtin, "escape", source=None, entry="../outside:create_plugin")
        self.write_plugin(builtin, "outside_ref", source=None, entry="outside:create_plugin")
        manager = self.make_manager()
        records = manager.discover()
        self.assertEqual([r.plugin_id for r in records], ["outside_ref"])
        self.assertTrue(any("escape" in w for w in manager.warnings))
        record = manager.load_plugin("outside_ref")
        self.assertEqual(record.status, STATUS_ERROR)
        self.assertIn("outside", record.error)
        self.assertFalse(any("outside" in name and name != "minireader" for name in sys.modules))
        self.assertNotIn("outside", sys.modules)
        self.assertNotIn("../outside:create_plugin", [r.manifest.entry for r in records])


# ---------------------------------------------------------------------------
# PluginBase / PluginContext in isolation (no manager)
# ---------------------------------------------------------------------------

class ContextAndBaseTests(PluginTestBase):
    def test_plugin_base_is_a_plain_class_with_no_op_hooks(self) -> None:
        self.assertFalse(issubclass(PluginBase, abc.ABC))
        self.assertNotIn("__abstractmethods__", PluginBase.__dict__)
        base = PluginBase()  # instantiable directly: no abstract methods
        self.assertIsNone(base.context)
        self.assertEqual(base.get_status(), {"plugin_id": "", "loaded": False})
        self.assertIsNone(base.on_enable())
        self.assertIsNone(base.on_disable())
        self.assertIsNone(base.on_unload())

        ctx = PluginContext("direct")
        base.on_load(ctx)
        self.assertIs(base.context, ctx)
        self.assertEqual(base.get_status(), {"plugin_id": "direct", "loaded": True})

    def test_subclass_without_super_init_still_gets_context(self) -> None:
        class Bare(PluginBase):
            def __init__(self):  # deliberately does not call super().__init__()
                pass

            def on_load(self, ctx):
                super().on_load(ctx)

        plugin = Bare()
        self.assertIsNone(plugin.context)
        self.assertEqual(plugin.get_status(), {"plugin_id": "", "loaded": False})
        ctx = PluginContext("bare")
        plugin.on_load(ctx)
        self.assertIs(plugin.context, ctx)
        self.assertEqual(plugin.get_status(), {"plugin_id": "bare", "loaded": True})

    def test_context_routes_every_call_to_injected_callbacks(self) -> None:
        seen: list = []
        saved: list = []

        def save_config_fn(data):
            saved.append(data)
            return (True, "stored")

        ctx = PluginContext(
            "routed",
            get_data_dir_fn=lambda: self.tmp / "ctx-data" / "routed",
            load_config_fn=lambda: {"loaded": True},
            save_config_fn=save_config_fn,
            register_entry_fn=lambda spec: seen.append(("register_entry", spec)),
            unregister_entries_fn=lambda: seen.append(("unregister_entries",)),
            open_book_fn=lambda book: seen.append(("open_book", book)),
            show_message_fn=lambda title, message, level: seen.append(("show_message", title, message, level)),
            current_theme_fn=lambda: "light",
            on_theme_changed_fn=lambda callback: seen.append(("on_theme_changed", callback)),
        )
        self.assertEqual(ctx.plugin_id, "routed")
        data_dir = ctx.get_data_dir()
        self.assertEqual(data_dir, self.tmp / "ctx-data" / "routed")
        self.assertTrue(data_dir.is_dir(), "get_data_dir must create the directory")
        self.assertEqual(ctx.load_config(), {"loaded": True})
        self.assertEqual(ctx.save_config({"a": 1}), (True, "stored"))
        self.assertEqual(saved, [{"a": 1}])
        self.assertEqual(ctx.current_theme(), "light")

        callback = lambda: "clicked"  # noqa: E731
        ctx.register_entry("btn", "Button", "tip", callback)
        registered = seen[-1]
        self.assertEqual(registered[0], "register_entry")
        spec = registered[1]
        self.assertIsInstance(spec, PluginEntrySpec)
        self.assertEqual(
            (spec.entry_id, spec.label, spec.tooltip, spec.callback, spec.plugin_id),
            ("btn", "Button", "tip", callback, "routed"),
        )
        self.assertEqual(ctx.entries, [], "manager-routed contexts keep no local registry")

        ctx.unregister_entries()
        self.assertEqual(seen[-1], ("unregister_entries",))
        ctx.open_book("BOOK")
        self.assertEqual(seen[-1], ("open_book", "BOOK"))
        ctx.show_message("Title", "Body")
        self.assertEqual(seen[-1], ("show_message", "Title", "Body", "info"))
        ctx.show_message("Title", "Body", "warning")
        self.assertEqual(seen[-1], ("show_message", "Title", "Body", "warning"))
        theme_cb = lambda theme: None  # noqa: E731
        ctx.on_theme_changed(theme_cb)
        self.assertEqual(seen[-1], ("on_theme_changed", theme_cb))

    def test_context_standalone_uses_plugin_storage_and_local_entries(self) -> None:
        with self.assertRaises(ValueError):
            PluginContext("../bad")
        ctx = PluginContext("standalone")
        data_dir = ctx.get_data_dir()
        self.assertEqual(data_dir, app_paths.user_data_dir() / "plugin_data" / "standalone")
        self.assertTrue(data_dir.is_dir())
        self.assertEqual(ctx.load_config(), {})
        self.assertEqual(ctx.save_config({"x": 1}), (True, ""))
        self.assertEqual(ctx.load_config(), {"x": 1})
        self.assertTrue((data_dir / CONFIG_FILE_NAME).is_file())
        ok, message = ctx.save_config([1, 2])  # type: ignore[arg-type]
        self.assertFalse(ok)
        self.assertTrue(message)
        self.assertEqual(ctx.load_config(), {"x": 1}, "a rejected save must not change the file")

        self.assertEqual(ctx.entries, [])
        ctx.register_entry("one", "One", "tip", lambda: 1)
        ctx.register_entry("two", "Two", "", lambda: 2)
        ctx.register_entry("three", "Three", callback=lambda: 3)  # tooltip is optional
        self.assertEqual([s.entry_id for s in ctx.entries], ["one", "two", "three"])
        two = ctx.entries[1]
        self.assertEqual((two.label, two.tooltip, two.plugin_id), ("Two", "", "standalone"))

        # re-registering the same entry id replaces it
        ctx.register_entry("one", "One again", "", lambda: 3)
        self.assertEqual([s.label for s in ctx.entries], ["One again", "Two", "Three"])
        self.assertEqual(ctx.entries[0].callback(), 3)
        ctx.unregister_entries()
        self.assertEqual(ctx.entries, [])

        # invalid registrations raise without changing anything
        for args, error in (
            (("", "Label", "", lambda: 1), ValueError),
            (("id", "", "", lambda: 1), ValueError),
            (("id", "Label", 123, lambda: 1), TypeError),
            (("id", "Label", "", "not callable"), TypeError),
        ):
            with self.subTest(args=args):
                with self.assertRaises(error):
                    ctx.register_entry(*args)
        self.assertEqual(ctx.entries, [])

        # standalone host-only capabilities are harmless no-ops / defaults
        self.assertIsNone(ctx.open_book(object()))
        self.assertIsNone(ctx.show_message("t", "m"))
        self.assertIsNone(ctx.show_message("t", "m", "error"))
        self.assertEqual(ctx.current_theme(), "dark")
        ctx.on_theme_changed(lambda theme: None)
        with self.assertRaises(TypeError):
            ctx.on_theme_changed("not callable")  # type: ignore[arg-type]

    def test_context_save_config_callback_failure_returns_false_not_raises(self) -> None:
        def refuse(data):
            raise RuntimeError("disk says no")

        ctx = PluginContext("x", save_config_fn=refuse)
        ok, message = ctx.save_config({"a": 1})
        self.assertFalse(ok)
        self.assertIn("disk says no", message)
        ok, message = ctx.save_config({"a": 1})
        self.assertFalse(ok)

    def test_context_current_theme_falls_back_to_default(self) -> None:
        ctx = PluginContext("x", current_theme_fn=lambda: None)
        self.assertEqual(ctx.current_theme(), "dark")
        ctx = PluginContext("x", current_theme_fn=lambda: "custom")
        self.assertEqual(ctx.current_theme(), "custom")


# ---------------------------------------------------------------------------
# no-Qt guarantee
# ---------------------------------------------------------------------------

class QtIsolationTests(PluginTestBase):
    PLUGINS_DIR = Path(ROOT) / "minireader" / "plugins"
    QT_ROOTS = {"PySide6", "PySide2", "PyQt5", "PyQt6", "PyQt4"}

    def test_plugin_sources_do_not_import_any_qt_binding(self) -> None:
        sources = sorted(self.PLUGINS_DIR.glob("*.py"))
        self.assertGreaterEqual(len(sources), 5)
        for source_file in sources:
            with self.subTest(file=source_file.name):
                tree = ast.parse(source_file.read_text(encoding="utf-8"), filename=str(source_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            root = alias.name.split(".")[0]
                            self.assertNotIn(root, self.QT_ROOTS, f"{source_file.name}: import {alias.name}")
                            self.assertFalse(
                                alias.name == "minireader.qt" or alias.name.startswith("minireader.qt."),
                                f"{source_file.name}: import {alias.name}",
                            )
                    elif isinstance(node, ast.ImportFrom):
                        module = node.module or ""
                        root = module.split(".")[0] if module else ""
                        self.assertNotIn(root, self.QT_ROOTS, f"{source_file.name}: from {module}")
                        if module == "minireader.qt" or module.startswith("minireader.qt."):
                            self.fail(f"{source_file.name}: from {module}")
                        if node.level == 0 and module == "minireader":
                            for alias in node.names:
                                self.assertNotEqual(alias.name, "qt", f"{source_file.name}: from minireader import qt")
                        if node.level >= 2 and root == "qt":
                            # `from ..qt import ...` from inside minireader.plugins resolves to minireader.qt
                            self.fail(f"{source_file.name}: relative import of minireader.qt")
                        if node.level >= 2 and not module:
                            for alias in node.names:
                                self.assertNotEqual(alias.name, "qt", f"{source_file.name}: relative import of qt")

    def test_importing_the_plugin_package_loads_no_qt_module(self) -> None:
        code = textwrap.dedent(
            """\
            import sys

            class QtBlocker:
                def find_spec(self, fullname, path=None, target=None):
                    top = fullname.split(".")[0]
                    if top in ("PySide6", "PySide2", "PyQt5", "PyQt6", "PyQt4"):
                        raise AssertionError("Qt binding import attempted: " + fullname)
                    if fullname == "minireader.qt" or fullname.startswith("minireader.qt."):
                        raise AssertionError("minireader.qt import attempted: " + fullname)
                    return None

            sys.meta_path.insert(0, QtBlocker())

            import minireader.plugins
            import minireader.plugins.manifest
            import minireader.plugins.base
            import minireader.plugins.storage
            import minireader.plugins.manager

            loaded_qt = [
                name for name in sys.modules
                if name == "minireader.qt" or name.startswith("minireader.qt.")
                or name.split(".")[0] in ("PySide6", "PySide2", "PyQt5", "PyQt6", "PyQt4")
            ]
            assert not loaded_qt, "unexpected Qt modules loaded: %r" % (loaded_qt,)
            print("QT_FREE_OK")
            """
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(
            result.returncode, 0,
            msg=f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        self.assertIn("QT_FREE_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
