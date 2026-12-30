"""Raw Win32 layer: everything the Qt API cannot express, or expresses less directly.

Design rules for this file:

* **Nothing here ever raises.** Every function is a guarded best-effort that returns a
  bool or a plain value. The app must still run on a non-Windows box or under the
  offscreen QPA plugin, where most of these calls have no meaning at all.
* **The Win32 calls are the fallback, not the first choice.** Qt already routes
  `setWindowOpacity()` through layered windows, and `Qt.Tool` already produces
  `WS_EX_TOOLWINDOW`. Those are used first because they are portable and already
  tested. What is implemented here is (a) what Qt simply does not expose - window text
  that differs from Qt's own title, forcing the tool-window bit on an existing HWND,
  reading a monitor's *work* area - and (b) a way to verify what Qt did.

## The DPI trap, which is the reason `monitor_work_area()` has two flavours

Qt reports widget geometry and screen geometry in **logical** (DPI-scaled) pixels.
`GetMonitorInfoW` returns **physical** pixels. On a 150% display a window at Qt-x=100
is at physical-x=150, so feeding a raw `rcWork` rect into `QRect.move()` puts the
window in the wrong place - and the bug only shows up on a scaled display, which is
exactly the kind of thing that ships broken.

So: `monitor_work_area(hwnd)` returns physical pixels and is documented as such, and
`logical_work_area(hwnd)` divides by the live device pixel ratio. The snapping code
takes its rects from Qt (`screen_rects()`) precisely to stay in one coordinate space.

## Layered windows and text quality

Setting `WS_EX_LAYERED` with `LWA_ALPHA` makes the whole window composited in
software. Mouse hit-testing is unaffected - `LWA_ALPHA` is not `LWA_COLORKEY`, so the
window does **not** become click-through - but Windows turns off ClearType
sub-pixel antialiasing for layered windows, so text edges go slightly soft the moment
opacity drops below 100%. That is why the default opacity is 100% and 失焦自动变淡
defaults to off: both are opt-in and the trade-off is stated in the settings panel.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

IS_WINDOWS = sys.platform == "win32"

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
LWA_ALPHA = 0x00000002

# SetWindowDisplayAffinity() values. WDA_MONITOR (Windows 7+) blacks the window out
# in captures; WDA_EXCLUDEFROMCAPTURE (Windows 10 2004+) removes it from captures
# entirely while it stays fully visible on the physical monitor.
WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GW_OWNER = 0x00000004

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
_SWP_QUIET = SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE

MONITOR_DEFAULTTONEAREST = 0x00000002

_LONG_PTR = ctypes.c_ssize_t


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


if IS_WINDOWS:  # pragma: no cover - exercised on the real platform
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    # SetWindowLongPtrW only exists in 64-bit user32; 32-bit builds export
    # SetWindowLongW under the same name via the SDK macro.
    _set_long = getattr(_user32, "SetWindowLongPtrW", None) or _user32.SetWindowLongW
    _get_long = getattr(_user32, "GetWindowLongPtrW", None) or _user32.GetWindowLongW

    _set_long.argtypes = [wintypes.HWND, ctypes.c_int, _LONG_PTR]
    _set_long.restype = _LONG_PTR
    _get_long.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_long.restype = _LONG_PTR

    _user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    _user32.SetWindowTextW.restype = wintypes.BOOL

    _user32.SetLayeredWindowAttributes.argtypes = [
        wintypes.HWND,
        wintypes.COLORREF,
        wintypes.BYTE,
        wintypes.DWORD,
    ]
    _user32.SetLayeredWindowAttributes.restype = wintypes.BOOL

    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HMONITOR

    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL

    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    _user32.IsWindowEnabled.restype = wintypes.BOOL
    _user32.GetLastActivePopup.argtypes = [wintypes.HWND]
    _user32.GetLastActivePopup.restype = wintypes.HWND
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND

    # SetWindowDisplayAffinity exists since Windows 7, resolved defensively like
    # GetDpiForWindow so an unexpected user32 can never break import.
    _set_display_affinity = getattr(_user32, "SetWindowDisplayAffinity", None)
    if _set_display_affinity is not None:
        _set_display_affinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        _set_display_affinity.restype = wintypes.BOOL

    # GetDpiForWindow is Windows 10 1607+. Present on any supported machine, but
    # resolved defensively so an older user32 cannot break import.
    _get_dpi = getattr(_user32, "GetDpiForWindow", None)
    if _get_dpi is not None:
        _get_dpi.argtypes = [wintypes.HWND]
        _get_dpi.restype = wintypes.UINT

    # 隐私模式的唤醒键靠轮询读，不注册成热键：GetAsyncKeyState 是唯一能问"这个键
    # 现在是否按着"的 Win32 接口。和 GetDpiForWindow 一样防御式解析，老 user32 上
    # 缺了它只会让 is_key_down() 永远返回 False，不会影响 import。
    _get_async_key_state = getattr(_user32, "GetAsyncKeyState", None)
    if _get_async_key_state is not None:
        _get_async_key_state.argtypes = [ctypes.c_int]
        _get_async_key_state.restype = ctypes.c_short
else:  # pragma: no cover
    _user32 = None
    _set_long = _get_long = _get_dpi = None
    _get_async_key_state = None
    _set_display_affinity = None


def hwnd_of(widget) -> int:
    """The native window handle behind a QWidget, or 0.

    `winId()` realises a handle without showing the window, so this is safe to call on
    a hidden widget - the self-check relies on that.
    """
    try:
        return int(widget.winId())
    except Exception:  # noqa: BLE001 - a destroyed widget must not raise
        return 0


def set_window_text(hwnd: int, text: str) -> bool:
    """Set the real window title, bypassing Qt's own cache.

    Used for 标题伪装. `QWidget.setWindowTitle()` is the primary path; this is what
    makes the change visible to anything that reads the HWND directly (window
    enumerators, capture tools, accessibility clients) even when Qt believes the title
    is unchanged.
    """
    if not IS_WINDOWS or not hwnd or _user32 is None:
        return False
    try:
        return bool(_user32.SetWindowTextW(wintypes.HWND(hwnd), str(text)))
    except Exception:  # noqa: BLE001
        return False


def set_layered_alpha(hwnd: int, opacity: float) -> bool:
    """Uniform window opacity via `WS_EX_LAYERED` + `LWA_ALPHA`.

    This is what `QWidget.setWindowOpacity()` does internally. Kept as an explicit
    implementation because it is the one place where the Windows call is documented to
    have a visible side effect (loss of ClearType), and because a caller may want to
    pin a value Qt's animation is not currently driving.

    `opacity` is 0.0-1.0; clamped, never raises. Returns False off Windows.
    """
    if not IS_WINDOWS or not hwnd or _user32 is None:
        return False
    try:
        alpha = int(round(max(0.0, min(1.0, float(opacity))) * 255))
        ex = _get_long(wintypes.HWND(hwnd), GWL_EXSTYLE)
        if not ex & WS_EX_LAYERED:
            _set_long(wintypes.HWND(hwnd), GWL_EXSTYLE, ex | WS_EX_LAYERED)
        return bool(
            _user32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, alpha, LWA_ALPHA)
        )
    except Exception:  # noqa: BLE001
        return False


def clear_layered(hwnd: int, opacity: float = 1.0) -> bool:
    """Return the window to opaque and drop `WS_EX_LAYERED`.

    Worth doing rather than leaving a 100%-alpha layered window in place: an opaque
    layered window still pays the software-compositing cost and still loses ClearType.
    """
    if not IS_WINDOWS or not hwnd or _user32 is None:
        return False
    try:
        ex = _get_long(wintypes.HWND(hwnd), GWL_EXSTYLE)
        if ex & WS_EX_LAYERED:
            _user32.SetLayeredWindowAttributes(wintypes.HWND(hwnd), 0, 255, LWA_ALPHA)
            _set_long(wintypes.HWND(hwnd), GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
        return True
    except Exception:  # noqa: BLE001
        return False


def set_tool_window(hwnd: int, enabled: bool = True) -> bool:
    """Add or remove `WS_EX_TOOLWINDOW`, i.e. hide/show the taskbar button.

    `Qt.Tool` is the portable way to get this and is what the app uses. Two Windows
    details make the raw form worth having:

    * The style change only takes effect for the *shell* after the frame is refreshed,
      hence `SWP_FRAMECHANGED` with the quiet flags (no move, resize, z-order or
      activation side effects).
    * `WS_EX_APPWINDOW` must be cleared at the same time, because it wins over
      `WS_EX_TOOLWINDOW`: setting only the tool bit can leave the taskbar button on
      screen and look like the call did nothing.
    """
    if not IS_WINDOWS or not hwnd or _user32 is None:
        return False
    try:
        ex = _get_long(wintypes.HWND(hwnd), GWL_EXSTYLE)
        if enabled:
            ex = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        else:
            ex = (ex & ~WS_EX_TOOLWINDOW) | WS_EX_APPWINDOW
        _set_long(wintypes.HWND(hwnd), GWL_EXSTYLE, ex)
        _user32.SetWindowPos(wintypes.HWND(hwnd), None, 0, 0, 0, 0, _SWP_QUIET | SWP_FRAMECHANGED)
        return True
    except Exception:  # noqa: BLE001
        return False


def is_window_visible(hwnd: int) -> bool:
    if not IS_WINDOWS or not hwnd or _user32 is None:
        return False
    try:
        return bool(_user32.IsWindowVisible(wintypes.HWND(hwnd)))
    except Exception:  # noqa: BLE001
        return False


def _positive_hwnd(value) -> int:
    try:
        if isinstance(value, bool):
            return 0
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return result if result > 0 else 0


def has_owned_native_modal_dialog(hwnds) -> bool:
    """Does one of these visible windows own a visible native modal popup?

    Windows disables the owner while a native dialog (for example the IFileDialog
    behind QFileDialog) is running. A disabled window alone is not enough: a
    minimised or busy window must not stop mouse-leave hiding. So require the
    second signal too - GetLastActivePopup returns a different, visible window
    whose GW_OWNER chain leads back into the supplied host/owned-window set.
    Read-only, best-effort and always False off Windows or on malformed input.
    """
    if not IS_WINDOWS or _user32 is None:
        return False
    try:
        owners = {
            hwnd for hwnd in (_positive_hwnd(value) for value in hwnds) if hwnd
        }
        if not owners:
            return False
        for owner in owners:
            try:
                owner_hwnd = wintypes.HWND(owner)
                if not _user32.IsWindow(owner_hwnd):
                    continue
                if not _user32.IsWindowVisible(owner_hwnd):
                    continue
                if _user32.IsWindowEnabled(owner_hwnd):
                    continue
                popup = _user32.GetLastActivePopup(owner_hwnd)
                popup_hwnd = _positive_hwnd(popup)
                if not popup_hwnd or popup_hwnd == owner:
                    continue
                if not _user32.IsWindow(wintypes.HWND(popup_hwnd)):
                    continue
                if not _user32.IsWindowVisible(wintypes.HWND(popup_hwnd)):
                    continue
                current = popup_hwnd
                for _ in range(32):
                    if current in owners:
                        return True
                    parent = _user32.GetWindow(wintypes.HWND(current), GW_OWNER)
                    parent_hwnd = _positive_hwnd(parent)
                    if not parent_hwnd or parent_hwnd == current:
                        break
                    current = parent_hwnd
            except Exception:  # noqa: BLE001 - one stale handle must not stop the scan
                continue
        return False
    except Exception:  # noqa: BLE001
        return False


def set_capture_protection(hwnd: int, enabled: bool) -> str:
    """Exclude (or un-exclude) this window from screen capture and screen sharing.

    Unlike hiding (`hide()`) or fading to alpha 0.01, display affinity leaves the
    window completely visible and interactive on the physical screen: only capture
    paths (PrintScreen, Snipping Tool, QQ/WeChat screenshots, Teams/Meeting screen
    share, OBS) stop seeing its content.

    Returns a status string rather than a bare bool so the caller can tell the user
    *how* it is protected:

    * ``"excluded"``    - ``WDA_EXCLUDEFROMCAPTURE`` accepted: window absent from capture.
    * ``"black"``       - fallback ``WDA_MONITOR`` accepted: window is a black box in capture.
    * ``"off"``         - protection successfully removed.
    * ``"unsupported"`` - non-Windows, no HWND, missing API or every Win32 call failed.

    Never raises. Note that native child HWNDs hosted by heavyweight embedded
    renderers (Chromium/WebEngine, WebView2) may need their own HWNDs covered; this
    covers the widget HWND it is given.
    """
    if not IS_WINDOWS or not hwnd or _user32 is None or _set_display_affinity is None:
        return "unsupported"
    try:
        target = wintypes.HWND(hwnd)
        if not enabled:
            ok = bool(_set_display_affinity(target, WDA_NONE))
            return "off" if ok else "unsupported"
        if bool(_set_display_affinity(target, WDA_EXCLUDEFROMCAPTURE)):
            return "excluded"
        # Windows 10 builds before 2004 reject 0x11 with ERROR_INVALID_PARAMETER;
        # blacking out capture is still far safer than leaking the page.
        if bool(_set_display_affinity(target, WDA_MONITOR)):
            return "black"
        return "unsupported"
    except Exception:  # noqa: BLE001
        return "unsupported"


def set_mouse_passthrough(hwnd: int, enabled: bool) -> bool:
    """Make mouse clicks fall through this window to the application underneath.

    `WS_EX_TRANSPARENT` alone only controls paint order on some window classes; the
    reliable hit-test bypass is `WS_EX_TRANSPARENT` on a *layered* window. So enabling
    adds both `WS_EX_LAYERED` and `WS_EX_TRANSPARENT` and calls `SetWindowPos` with
    `SWP_FRAMECHANGED` (without it Windows caches the old non-client style).

    Disabling removes **only** `WS_EX_TRANSPARENT`, never `WS_EX_LAYERED`: Qt may be
    relying on `WS_EX_LAYERED` for `windowOpacity` < 100% right now. Qt itself drops
    `WS_EX_LAYERED` when opacity returns to 100%, so callers that keep passthrough on
    across opacity changes should re-assert `set_mouse_passthrough(hwnd, True)` after
    changing opacity (the call is idempotent).

    Never raises; returns False off Windows or when the style change cannot be applied.
    """
    if not IS_WINDOWS or not hwnd or _user32 is None or _set_long is None or _get_long is None:
        return False
    try:
        target = wintypes.HWND(hwnd)
        ex = int(_get_long(target, GWL_EXSTYLE))
        if enabled:
            wanted = ex | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            wanted = ex & ~WS_EX_TRANSPARENT
        _set_long(target, GWL_EXSTYLE, wanted)
        _user32.SetWindowPos(
            target, None, 0, 0, 0, 0, _SWP_QUIET | SWP_FRAMECHANGED
        )
        actual = int(_get_long(target, GWL_EXSTYLE))
        if enabled:
            return bool(actual & WS_EX_TRANSPARENT)
        return not bool(actual & WS_EX_TRANSPARENT)
    except Exception:  # noqa: BLE001
        return False


def device_pixel_ratio(hwnd: int, fallback: float = 1.0) -> float:
    """The window's DPI scale (1.0 at 96 dpi, 1.5 at 150%)."""
    if not IS_WINDOWS or not hwnd or _get_dpi is None:
        return fallback
    try:
        dpi = int(_get_dpi(wintypes.HWND(hwnd)))
        return (dpi / 96.0) if dpi > 0 else fallback
    except Exception:  # noqa: BLE001
        return fallback


def monitor_work_area(hwnd: int) -> tuple[int, int, int, int] | None:
    """The nearest monitor's work area (excludes the taskbar) in **physical** pixels.

    Physical, not logical: see the DPI trap in the module docstring. Use
    `logical_work_area()` if the result will be compared with Qt geometry.
    """
    if not IS_WINDOWS or not hwnd or _user32 is None:
        return None
    try:
        monitor = _user32.MonitorFromWindow(wintypes.HWND(hwnd), MONITOR_DEFAULTTONEAREST)
        if not monitor:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        work = info.rcWork
        return (int(work.left), int(work.top), int(work.right - work.left), int(work.bottom - work.top))
    except Exception:  # noqa: BLE001
        return None


def logical_work_area(hwnd: int, fallback_dpr: float = 1.0) -> tuple[int, int, int, int] | None:
    """`monitor_work_area()` converted into the coordinate space Qt uses."""
    rect = monitor_work_area(hwnd)
    if rect is None:
        return None
    dpr = device_pixel_ratio(hwnd, fallback_dpr) or 1.0
    if dpr == 1.0:
        return rect
    x, y, w, h = rect
    return (int(round(x / dpr)), int(round(y / dpr)), int(round(w / dpr)), int(round(h / dpr)))


def is_key_down(vk: int) -> bool:
    """Is that virtual-key code held down *right now*? Polling, not an event.

    This is the read half of 隐私模式's wake key. The key is deliberately **not**
    registered with `RegisterHotKey`: a global hotkey fires once on the press and
    cannot answer "is it still held", and registering Ctrl+Shift would steal that chord
    from every other program in the session.

    GetAsyncKeyState's low bit means "pressed since the last call" and its high bit means
    "down now"; only the high bit is used, so polling twice cannot produce a phantom
    press. Returns False off Windows, on any error, and for a nonsensical code - this
    module never raises.
    """
    if not IS_WINDOWS or _user32 is None or _get_async_key_state is None:
        return False
    try:
        return bool(int(_get_async_key_state(int(vk))) & 0x8000)
    except Exception:  # noqa: BLE001
        return False


def keys_all_down(vks) -> bool:
    """Are *all* of those virtual keys held? False for an empty list, on purpose.

    The empty case is load-bearing: an unset 唤醒键 parses to an empty list, and
    `all([])` is True - which would mean "the user is holding every key of the empty
    set", i.e. the window would reveal itself to anyone who merely moved the mouse over
    it. "No wake key" has to mean "never reveals", so the empty list answers False.
    """
    try:
        codes = [int(vk) for vk in vks or ()]
    except Exception:  # noqa: BLE001
        return False
    if not codes:
        return False
    return all(is_key_down(vk) for vk in codes)


def describe() -> str:
    """One line for `--check`, so a bug report shows whether this layer loaded."""
    if not IS_WINDOWS:
        return f"非 Windows（{sys.platform}），Win32 层整体停用"
    have = []
    if _get_dpi is not None:
        have.append("GetDpiForWindow")
    if hasattr(_user32, "SetWindowLongPtrW"):
        have.append("SetWindowLongPtrW")
    if _set_display_affinity is not None:
        have.append("SetWindowDisplayAffinity")
    return "user32 已加载" + (f"（{', '.join(have)}）" if have else "")
