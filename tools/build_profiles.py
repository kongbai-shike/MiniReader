"""Build-profile policy for MiniReader's PyInstaller bundle.

This module is intentionally pure stdlib and has no PySide6/PyInstaller imports.
``MiniReader.spec`` consumes it while packaging; tests can exercise the same
rules without starting a real build.
"""

from __future__ import annotations

PROFILES = ("lite", "standard", "full")
DEFAULT_PROFILE = "full"

# Builtin plugins, in inclusion order, and the optional dependencies owned by
# the online-books plugin.  Lite ships no network/online stack at all.
ONLINE_BOOKS = "online_books"
WEB_READER = "web_reader"
ONLINE_RUNTIME_MODULES = (
    "bs4",
    "soupsieve",
    "lxml",
    "lxml.html",
    "lxml.etree",
    "py_mini_racer",
    "Crypto",
    "brotli",
    "zstandard",
    "charset_normalizer",
    "zhconv",
)

# Qt modules omitted from lite/standard.  The actual files are removed again
# by pyside6_wanted(); excluding them here also keeps them out of Analysis.
PYSIDE6_OPTIONAL_MODULES = (
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.QtWebChannelQuick",
    "PySide6.QtWebSockets",
    "PySide6.QtWebView",
    "PySide6.QtQml",
    "PySide6.QtQmlModels",
    "PySide6.QtQmlWorkerScript",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
)

# Minimal Qt runtime for local-only UI and online-books without WebEngine.
# These names are lower-case because matching is case-insensitive.
CORE_PYSIDE6_DLLS = frozenset(
    {
        "qt6core.dll",
        "qt6gui.dll",
        "qt6widgets.dll",
        "qt6network.dll",
        "qt6opengl.dll",
        "qt6openglwidgets.dll",
        "qt6svg.dll",
        "pyside6.abi3.dll",
    }
)
CORE_PYSIDE6_PYDS = frozenset(
    {
        "qtcore.pyd",
        "qtgui.pyd",
        "qtwidgets.pyd",
        "qtnetwork.pyd",
        "qtopengl.pyd",
        "qtopenglwidgets.pyd",
        "qtsvg.pyd",
    }
)
CORE_PYSIDE6_PLUGINS = frozenset(
    {
        "platforms/qwindows.dll",
        "platforms/qoffscreen.dll",
        "styles/qmodernwindowsstyle.dll",
        "imageformats/qgif.dll",
        "imageformats/qicns.dll",
        "imageformats/qico.dll",
        "imageformats/qjpeg.dll",
        "imageformats/qsvg.dll",
        "imageformats/qtga.dll",
        "imageformats/qtiff.dll",
        "imageformats/qwbmp.dll",
        "imageformats/qwebp.dll",
        "iconengines/qsvgicon.dll",
        "tls/qcertonlybackend.dll",
        "tls/qopensslbackend.dll",
        "tls/qschannelbackend.dll",
    }
)
_CPP_RUNTIME_PREFIXES = ("msvcp140", "vcruntime140", "concrt140")
_OPTIONAL_OPENGL = {"opengl32sw.dll": "drop_software_opengl"}


def normalize_profile(value: str | None) -> str:
    """Return lite/standard/full; reject unknown values explicitly."""
    profile = (value or "").strip().lower() or DEFAULT_PROFILE
    if profile not in PROFILES:
        raise ValueError(
            f"Invalid MR_PROFILE={value!r}; expected one of: {', '.join(PROFILES)}"
        )
    return profile


def plugin_names(profile: str) -> tuple[str, ...]:
    """Builtin plugin directories to ship for this profile."""
    if profile == "lite":
        return ()
    if profile == "standard":
        return (ONLINE_BOOKS,)
    if profile == "full":
        return (ONLINE_BOOKS, WEB_READER)
    raise ValueError(f"unknown profile: {profile!r}")


def online_runtime_enabled(profile: str) -> bool:
    return profile in ("standard", "full")


def web_reader_enabled(profile: str) -> bool:
    return profile == "full"


def profile_excludes(profile: str, *, use_pyside6: bool) -> list[str]:
    """Module names added to the spec's base EXCLUDES for a profile."""
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r}")
    excluded: list[str] = []
    if profile == "lite":
        excluded.extend(("minireader.plugins.builtin.online_books", "minireader.plugins.builtin.web_reader"))
        excluded.extend(ONLINE_RUNTIME_MODULES)
    elif profile == "standard":
        excluded.append("minireader.plugins.builtin.web_reader")
    if use_pyside6 and profile != "full":
        excluded.extend(PYSIDE6_OPTIONAL_MODULES)
    return excluded


def pyside6_wanted(
    dest: str,
    profile: str,
    *,
    drop_software_opengl: bool = False,
    keep_angle: bool = False,
) -> bool:
    """Decide whether a PyInstaller entry belongs in the PySide6 runtime.

    Non-PySide6 entries always pass.  Lite/standard use the compact allowlist.
    Full keeps all shipped Qt DLL/PYD/resource machinery, including WebEngine,
    and only drops debug-only resource snapshots and build artefacts from QML.
    """
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r}")
    normalized = str(dest).replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized.lower().startswith("pyside6/"):
        return True

    relative = normalized[len("PySide6/"):]
    low = relative.lower()
    if profile == "full":
        return _full_pyside6_wanted(low)

    if "/" not in low:
        if low == "qt.conf":
            return True
        if low.endswith(".pyd"):
            return low in CORE_PYSIDE6_PYDS
        if low.endswith(".dll"):
            if low in CORE_PYSIDE6_DLLS or low.startswith(_CPP_RUNTIME_PREFIXES):
                return True
            if low in _OPTIONAL_OPENGL:
                return not drop_software_opengl
            if keep_angle and low in {"libegl.dll", "libglesv2.dll", "d3dcompiler_47.dll"}:
                return True
            return False
        # Docs, .pyi stubs, extra launchers and pyside6qml are not runtime needs.
        return False

    if low.startswith("plugins/"):
        return low[len("plugins/"):] in CORE_PYSIDE6_PLUGINS
    # No QML engine, translation catalogue or Chromium/WebEngine resources.
    return False


def _full_pyside6_wanted(low: str) -> bool:
    """Conservative Full policy: keep every runtime component and WebEngine."""
    if "/" not in low:
        if low in {"qt.conf", "qtwebengineprocess.exe"}:
            return True
        return low.endswith((".dll", ".pyd"))
    if low.startswith("qml/"):
        # This wheel ships compiler .obj/.cpp leftovers in qml/.  They are not
        # loaded at runtime; all actual QML files and plugins stay in place.
        return not low.endswith((".obj", ".cpp"))
    if low.startswith("resources/"):
        # Release .pak and .bin files stay. Only debug snapshots/devtools paks
        # are omitted; they are never used by the release QtWebEngineProcess.
        return not low.endswith((".debug.pak", ".debug.bin"))
    if low.startswith(("plugins/", "translations/")):
        return True
    # Unknown extra data is not required by the frozen runtime.
    return False
