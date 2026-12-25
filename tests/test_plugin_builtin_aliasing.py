"""Bundled plugins keep one module identity across lazy canonical UI imports."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


_PROBE = r"""
import importlib
import sys
import tempfile
from pathlib import Path

from minireader.plugins import PluginManager, PluginStateStore

root = Path(tempfile.mkdtemp(prefix="mr-builtin-alias-"))
manager = PluginManager(
    builtin_dir=Path("minireader/plugins/builtin"),
    user_dir=root / "user_plugins",
    data_root=root / "data",
    state_store=PluginStateStore(root / "data/plugins_state.json"),
    app_version="1.0.1",
)
manager.discover()
loaded = []
try:
    for plugin_id, ui_suffix in (
        ("online_books", "ui.online_books_dialog"),
        ("web_reader", "ui.web_reader_dialog"),
    ):
        record = manager.enable_plugin(plugin_id)
        assert record.status == "enabled", record.error
        synthetic_root = sys.modules[type(record.instance).__module__.rsplit(".", 1)[0]]
        canonical = "minireader.plugins.builtin." + plugin_id
        assert canonical not in loaded
        loaded.append(canonical)
        assert sys.modules[canonical] is synthetic_root

        # The UI module is intentionally absent until its entry is invoked.
        assert canonical + "." + ui_suffix not in sys.modules
        ui = importlib.import_module(canonical + "." + ui_suffix)
        canonical_models = importlib.import_module(canonical + ".models") if plugin_id == "online_books" else None
        if canonical_models is not None:
            synthetic_models = sys.modules[synthetic_root.__name__ + ".models"]
            assert canonical_models is synthetic_models
            assert ui.OnlineBookMeta is synthetic_models.OnlineBookMeta
        assert any(name.startswith(canonical + ".ui.") for name in sys.modules)

    # Aliases are not extra copies: every eagerly loaded canonical module IS
    # the corresponding synthetic module.  UI modules are lazy and therefore
    # exist only under their canonical names, exactly once.
    canonical_root = sys.modules[loaded[0]]
    synthetic_name = canonical_root.__name__
    assert synthetic_name.startswith("_minireader_plugin_online_books_")
    eagerly_loaded = {
        name[len(synthetic_name):]: module
        for name, module in sys.modules.items()
        if name == synthetic_name or name.startswith(synthetic_name + ".")
    }
    assert len(eagerly_loaded) >= 10
    for suffix, module in eagerly_loaded.items():
        assert sys.modules[loaded[0] + suffix] is module, suffix
    assert loaded[0] + ".ui.online_books_dialog" in sys.modules
finally:
    for plugin_id in ("online_books", "web_reader"):
        if manager.get_record(plugin_id) is not None:
            manager.unload_plugin(plugin_id)

for name in list(sys.modules):
    assert not name.startswith("_minireader_plugin_online_books_"), name
    assert not name.startswith("_minireader_plugin_web_reader_"), name
    assert not name.startswith("minireader.plugins.builtin.online_books"), name
    assert not name.startswith("minireader.plugins.builtin.web_reader"), name
builtin = importlib.import_module("minireader.plugins.builtin")
assert not hasattr(builtin, "online_books")
assert not hasattr(builtin, "web_reader")
print("ALIAS_OK")
"""


class BundledPluginAliasingTests(unittest.TestCase):
    def test_canonical_absolute_imports_reuse_manager_loaded_modules(self) -> None:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        result = subprocess.run(
            [sys.executable, "-c", _PROBE],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        details = json.dumps(
            {"returncode": result.returncode, "stdout": result.stdout[-2000:], "stderr": result.stderr[-4000:]},
            ensure_ascii=False,
        )
        self.assertEqual(result.returncode, 0, details)
        self.assertIn("ALIAS_OK", result.stdout, details)


if __name__ == "__main__":
    unittest.main()
