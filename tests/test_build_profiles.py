"""Static policy tests for MiniReader's build-profile matrix.

These tests deliberately do not run PyInstaller or Qt.  They pin down the
pure build policy shared by ``MiniReader.spec`` and ``build.bat`` so a profile
typo, a dropped core dependency, or a WebEngine leak into Lite is caught before
an expensive bundle build.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from tools import build_profiles as bp


ROOT = Path(__file__).resolve().parents[1]


class NormalizeProfileTests(unittest.TestCase):
    def test_default_is_full(self):
        self.assertEqual(bp.normalize_profile(None), "full")
        self.assertEqual(bp.normalize_profile(""), "full")
        self.assertEqual(bp.normalize_profile("  "), "full")

    def test_known_profiles_are_case_and_space_insensitive(self):
        self.assertEqual(bp.normalize_profile(" LITE "), "lite")
        self.assertEqual(bp.normalize_profile("Standard"), "standard")
        self.assertEqual(bp.normalize_profile("FULL"), "full")

    def test_unknown_profile_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "MR_PROFILE"):
            bp.normalize_profile("minimal")
        with self.assertRaises(ValueError):
            bp.plugin_names("unknown")


class ProfilePolicyTests(unittest.TestCase):
    def test_builtin_plugins_by_profile(self):
        self.assertEqual(bp.plugin_names("lite"), ())
        self.assertEqual(bp.plugin_names("standard"), ("online_books",))
        self.assertEqual(bp.plugin_names("full"), ("online_books", "web_reader"))
        self.assertTrue(bp.online_runtime_enabled("standard"))
        self.assertTrue(bp.online_runtime_enabled("full"))
        self.assertFalse(bp.online_runtime_enabled("lite"))
        self.assertTrue(bp.web_reader_enabled("full"))
        self.assertFalse(bp.web_reader_enabled("standard"))
        self.assertFalse(bp.web_reader_enabled("lite"))

    def test_lite_excludes_online_code_and_runtime_dependencies(self):
        excluded = bp.profile_excludes("lite", use_pyside6=True)
        for name in (
            "minireader.plugins.builtin.online_books",
            "minireader.plugins.builtin.web_reader",
            "py_mini_racer",
            "lxml",
            "bs4",
            "soupsieve",
            "Crypto",
            "brotli",
            "zstandard",
            "charset_normalizer",
            "zhconv",
        ):
            self.assertIn(name, excluded)
        # The local reader's core Python/Qt modules must never be excluded.
        for name in ("PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets", "PySide6.QtNetwork"):
            self.assertNotIn(name, excluded)

    def test_standard_keeps_online_books_but_not_web_reader_or_webengine(self):
        excluded = bp.profile_excludes("standard", use_pyside6=True)
        self.assertNotIn("minireader.plugins.builtin.online_books", excluded)
        self.assertIn("minireader.plugins.builtin.web_reader", excluded)
        for optional in ("py_mini_racer", "lxml", "bs4", "Crypto", "zhconv"):
            self.assertNotIn(optional, excluded)
        for module in (
            "PySide6.QtWebEngineCore",
            "PySide6.QtWebEngineWidgets",
            "PySide6.QtWebChannel",
            "PySide6.QtWebSockets",
            "PySide6.QtQml",
            "PySide6.QtQuick",
            "PySide6.QtQuick3D",
            "PySide6.QtQuickWidgets",
        ):
            self.assertIn(module, excluded)
        self.assertNotIn("PySide6.QtNetwork", excluded)

    def test_full_has_no_profile_exclusions(self):
        self.assertEqual(bp.profile_excludes("full", use_pyside6=True), [])
        self.assertEqual(bp.profile_excludes("full", use_pyside6=False), [])

    def test_non_pyside6_binding_is_untouched_by_pyside_rules(self):
        self.assertNotIn("PySide6.QtQuick", bp.profile_excludes("standard", use_pyside6=False))
        self.assertTrue(bp.pyside6_wanted("PyQt5/Qt5/bin/Qt5Core.dll", "lite"))


class PySide6TrimTests(unittest.TestCase):
    def test_lite_and_standard_keep_the_core_runtime(self):
        keep = (
            "PySide6/Qt6Core.dll",
            "PySide6/Qt6Gui.dll",
            "PySide6/Qt6Widgets.dll",
            "PySide6/Qt6Network.dll",
            "PySide6/Qt6OpenGL.dll",
            "PySide6/Qt6OpenGLWidgets.dll",
            "PySide6/Qt6Svg.dll",
            "PySide6/pyside6.abi3.dll",
            "PySide6/QtCore.pyd",
            "PySide6/QtGui.pyd",
            "PySide6/QtWidgets.pyd",
            "PySide6/QtNetwork.pyd",
            "PySide6/QtOpenGL.pyd",
            "PySide6/QtOpenGLWidgets.pyd",
            "PySide6/QtSvg.pyd",
            "PySide6/opengl32sw.dll",
            "PySide6/qt.conf",
            "PySide6/msvcp140.dll",
            "PySide6/msvcp140_1.dll",
            "PySide6/msvcp140_2.dll",
            "PySide6/vcruntime140.dll",
            "PySide6/vcruntime140_1.dll",
        )
        for profile in ("lite", "standard"):
            for dest in keep:
                with self.subTest(profile=profile, dest=dest):
                    self.assertTrue(bp.pyside6_wanted(dest, profile))

    def test_core_qwindows_style_image_and_tls_plugins_are_kept(self):
        for dest in (
            "PySide6/plugins/platforms/qwindows.dll",
            "PySide6/plugins/platforms/qoffscreen.dll",
            "PySide6/plugins/styles/qmodernwindowsstyle.dll",
            "PySide6/plugins/imageformats/qico.dll",
            "PySide6/plugins/imageformats/qjpeg.dll",
            "PySide6/plugins/imageformats/qwebp.dll",
            "PySide6/plugins/iconengines/qsvgicon.dll",
            "PySide6/plugins/tls/qschannelbackend.dll",
            "PySide6/plugins/tls/qopensslbackend.dll",
        ):
            for profile in ("lite", "standard"):
                with self.subTest(profile=profile, dest=dest):
                    self.assertTrue(bp.pyside6_wanted(dest, profile))

    def test_lite_and_standard_drop_webengine_quick_qml_and_dead_qt(self):
        reject = (
            "PySide6/Qt6WebEngineCore.dll",
            "PySide6/Qt6WebEngineQuick.dll",
            "PySide6/Qt6Quick.dll",
            "PySide6/Qt6Qml.dll",
            "PySide6/Qt6WebChannel.dll",
            "PySide6/Qt6WebSockets.dll",
            "PySide6/Qt6Sql.dll",
            "PySide6/Qt6Test.dll",
            "PySide6/QtWebEngineCore.pyd",
            "PySide6/QtQuick.pyd",
            "PySide6/QtQml.pyd",
            "PySide6/QtSql.pyd",
            "PySide6/QtTest.pyd",
            "PySide6/QtWebEngineProcess.exe",
            "PySide6/pyside6qml.abi3.dll",
            "PySide6/resources/qtwebengine_resources.pak",
            "PySide6/qml/QtQuick.2/qmldir",
            "PySide6/translations/qtwebengine_zh-CN.qm",
            "PySide6/plugins/platforms/qwebgl.dll",
            "PySide6/plugins/generic/qtuiotouchplugin.dll",
            "PySide6/plugins/qmltooling/qmldbg_tcp.dll",
        )
        for profile in ("lite", "standard"):
            for dest in reject:
                with self.subTest(profile=profile, dest=dest):
                    self.assertFalse(bp.pyside6_wanted(dest, profile))

    def test_software_opengl_and_angle_remain_explicit_switches(self):
        self.assertFalse(
            bp.pyside6_wanted("PySide6/opengl32sw.dll", "standard", drop_software_opengl=True)
        )
        self.assertTrue(bp.pyside6_wanted("PySide6/opengl32sw.dll", "standard"))
        for name in ("libegl.dll", "libglesv2.dll", "d3dcompiler_47.dll"):
            with self.subTest(name=name):
                self.assertFalse(bp.pyside6_wanted("PySide6/" + name, "standard"))
                self.assertTrue(bp.pyside6_wanted("PySide6/" + name, "standard", keep_angle=True))

    def test_full_is_conservative_for_webengine_resources_and_plugins(self):
        for dest in (
            "PySide6/Qt6WebEngineCore.dll",
            "PySide6/Qt6WebEngineWidgets.dll",
            "PySide6/QtWebEngineCore.pyd",
            "PySide6/QtWebEngineProcess.exe",
            "PySide6/Qt6Quick.dll",
            "PySide6/Qt6Qml.dll",
            "PySide6/Qt6Network.dll",
            "PySide6/qml/QtQuick.2/qmldir",
            "PySide6/qml/QtQuick/Controls/libqtquickcontrols2plugin.dll",
            "PySide6/resources/qtwebengine_resources.pak",
            "PySide6/resources/icudtl.dat",
            "PySide6/resources/v8_context_snapshot.bin",
            "PySide6/translations/qtwebengine_zh-CN.qm",
            "PySide6/translations/qtwebengine_locales/zh-CN.pak",
            "PySide6/plugins/platforms/qwindows.dll",
            "PySide6/plugins/platforms/qoffscreen.dll",
            "PySide6/plugins/networkinformation/qnetworklistmanager.dll",
        ):
            with self.subTest(dest=dest):
                self.assertTrue(bp.pyside6_wanted(dest, "full"))

    def test_full_drops_only_debug_and_compiler_leftovers(self):
        for dest in (
            "PySide6/qml/QtQuick/Foo/foo.cpp",
            "PySide6/qml/QtQuick/Foo/foo.obj",
            "PySide6/resources/qtwebengine_devtools_resources.debug.pak",
            "PySide6/resources/qtwebengine_resources_100p.debug.pak",
            "PySide6/resources/qtwebengine_resources_200p.debug.bin",
            "PySide6/qmllint.exe",
            "PySide6/include/QtCore/qglobal.h",
        ):
            with self.subTest(dest=dest):
                self.assertFalse(bp.pyside6_wanted(dest, "full"))

    def test_non_qt_files_and_windows_separators_are_safe(self):
        self.assertTrue(bp.pyside6_wanted("PySide6\\plugins\\platforms\\qwindows.dll", "standard"))
        self.assertFalse(bp.pyside6_wanted("PySide6\\plugins\\platforms\\qwebgl.dll", "standard"))
        self.assertTrue(bp.pyside6_wanted("pypdfium2_raw/libpdfium.dll", "lite"))
        self.assertTrue(bp.pyside6_wanted("assets/minireader.ico", "lite"))


class PackagingSourceContractTests(unittest.TestCase):
    def test_spec_uses_profile_policy_and_guards_optional_collections(self):
        spec = (ROOT / "MiniReader.spec").read_text(encoding="utf-8")
        for needle in (
            'os.environ.get("MR_PROFILE")',
            "_build_profiles.normalize_profile",
            "profile_excludes(PROFILE, use_pyside6=USE_PYSIDE6)",
            "pyside6_wanted(",
            "for _builtin_name in _build_profiles.plugin_names(PROFILE)",
            "if _build_profiles.online_runtime_enabled(PROFILE):",
            "if _build_profiles.web_reader_enabled(PROFILE):",
            "if _build_profiles.online_runtime_enabled(PROFILE)",
        ):
            self.assertIn(needle, spec)

    def test_build_script_is_ascii_and_supports_profiles(self):
        raw = (ROOT / "build.bat").read_bytes()
        raw.decode("ascii")  # cmd.exe decodes this file as GBK on some hosts.
        text = raw.decode("ascii")
        for needle in (
            'set "PROFILE=%MR_PROFILE%"',
            'if not defined PROFILE set "PROFILE=full"',
            'if /i "%ARG%"=="lite" set "PROFILE=lite"',
            'if /i "%ARG%"=="standard" set "PROFILE=standard"',
            'if /i "%ARG%"=="full" set "PROFILE=full"',
            'set "PROFILE_DIST=dist-lite"',
            'set "PROFILE_DIST=dist-standard"',
            'set "PROFILE_DIST=dist"',
            "MR_PROFILE",
            "dist-lite\\MiniReader\\MiniReader.exe",
            "dist-standard\\MiniReader\\MiniReader.exe",
        ):
            self.assertIn(needle, text)
        self.assertIn('--distpath %DIST%', text)
        self.assertNotIn("rmdir /s /q dist\n", text.lower())


if __name__ == "__main__":
    unittest.main()
