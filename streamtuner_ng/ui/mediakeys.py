"""OS-global media keys, so Play/Pause / Stop / Next / Prev work even when the window is
minimized or unfocused.

On **Windows** this grabs the dedicated media virtual-keys with `RegisterHotKey` (dependency-free,
via `ctypes`) on a tiny hidden hotkey-sink widget whose `nativeEvent` receives only `WM_HOTKEY`
(avoiding an app-wide native event filter on every mouse/paint/timer message). On every other
platform `install()` is a graceful no-op and returns False — the focused-window `QShortcut`s in
the main window still handle the keys while the app is focused.

No extra dependencies: only `ctypes` (stdlib) and Qt, both already required.
"""

from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import QAbstractNativeEventFilter, Qt, QTimer

# Windows virtual-key codes for the dedicated media keys.
_VK_MEDIA = [
    ("play_pause", 0xB3),   # VK_MEDIA_PLAY_PAUSE
    ("stop",       0xB2),   # VK_MEDIA_STOP
    ("next",       0xB0),   # VK_MEDIA_NEXT_TRACK
    ("prev",       0xB1),   # VK_MEDIA_PREV_TRACK
]
_WM_HOTKEY = 0x0312
_MOD_NOREPEAT = 0x4000      # don't fire repeatedly while the key is held
_HOTKEY_BASE = 0xB100       # arbitrary id base for our RegisterHotKey ids


class _MSG(ctypes.Structure):
    """Minimal Win32 MSG layout (so we don't need ctypes.wintypes, which is Windows-only).
    ctypes fills in the x86/x64 padding from the field types."""
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_void_p),
        ("lParam", ctypes.c_void_p),
        ("time", ctypes.c_uint),
        ("pt_x", ctypes.c_long),
        ("pt_y", ctypes.c_long),
    ]


class MediaKeys(QAbstractNativeEventFilter):
    """Register OS-global media keys and dispatch them to callbacks.

    `handlers` maps action names ("play_pause", "stop", "next", "prev") to zero-arg callables.
    Windows-only today; elsewhere `install()` returns False and nothing is hooked.
    """

    def __init__(self, handlers: dict):
        super().__init__()
        self._handlers = handlers
        self._ids: dict[int, str] = {}      # RegisterHotKey id -> action name
        self._hwnd = 0
        self._sink = None
        self._installed = False

    def _create_sink(self):
        from PySide6.QtWidgets import QWidget

        owner = self

        class _HotkeySink(QWidget):
            def __init__(self):
                super().__init__()
                self.setWindowFlag(Qt.Tool, True)
                self.setAttribute(Qt.WA_DontShowOnScreen, True)
                self.setAttribute(Qt.WA_ShowWithoutActivating, True)
                self.setAttribute(Qt.WA_QuitOnClose, False)

            def nativeEvent(self, eventType, message):
                return owner.nativeEventFilter(eventType, message)

        return _HotkeySink()

    def install(self, hwnd: int) -> bool:
        """Grab the media keys on a dedicated hidden hotkey sink (Windows only). Returns True if at
        least one key was registered. Safe to call on any platform — non-Windows returns False."""
        if sys.platform != "win32" or not hwnd:
            return False
        if self._installed or self._ids or self._sink is not None:
            self.uninstall()
        registered: list[int] = []
        sink = None
        target_hwnd = 0
        user32 = None
        try:
            from PySide6.QtWidgets import QApplication
            if QApplication.instance() is None:
                return False
            user32 = ctypes.windll.user32
            # Pin argtypes: HWND is a 64-bit pointer — without c_void_p, ctypes' default c_int
            # truncates it on x64 and the registration silently targets the wrong window.
            user32.RegisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
            user32.RegisterHotKey.restype = ctypes.c_int
            user32.UnregisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int]
            user32.UnregisterHotKey.restype = ctypes.c_int
            sink = self._create_sink()
            target_hwnd = int(sink.winId())
            if not target_hwnd:
                raise RuntimeError("hotkey sink has no native window handle")
            for i, (name, vk) in enumerate(_VK_MEDIA):
                if name not in self._handlers:
                    continue
                hid = _HOTKEY_BASE + i
                if user32.RegisterHotKey(target_hwnd, hid, _MOD_NOREPEAT, vk):
                    self._ids[hid] = name
                    registered.append(hid)
            if not self._ids:
                sink.close()
                sink.deleteLater()
                return False
            self._sink = sink
            self._hwnd = target_hwnd
            self._installed = True
        except Exception:  # noqa: BLE001 — registration is best-effort; never block startup
            if user32 is not None and target_hwnd:
                for hid in registered:
                    try:
                        user32.UnregisterHotKey(target_hwnd, hid)
                    except Exception:  # noqa: BLE001
                        pass
            self._ids.clear()
            self._hwnd = 0
            self._installed = False
            if sink is not None:
                try:
                    sink.close()
                    sink.deleteLater()
                except Exception:  # noqa: BLE001
                    pass
            self._sink = None
            return False
        return self._installed

    def uninstall(self) -> None:
        """Release the global media-key grab (call on app quit). No-op if not installed."""
        if not self._installed and not self._ids and self._sink is None:
            return
        try:
            if self._ids and self._hwnd:
                user32 = ctypes.windll.user32
                for hid in list(self._ids):
                    user32.UnregisterHotKey(self._hwnd, hid)
        except Exception:  # noqa: BLE001
            pass
        sink, self._sink = self._sink, None
        if sink is not None:
            try:
                sink.close()
                sink.deleteLater()
            except Exception:  # noqa: BLE001
                pass
        self._ids.clear()
        self._hwnd = 0
        self._installed = False

    def _dispatch(self, fn) -> None:
        if not self._installed:
            return
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass

    def nativeEventFilter(self, eventType, message):
        # PySide6 contract: return (handled: bool, result: int).
        if self._ids:
            try:
                et = bytes(eventType)
            except Exception:  # noqa: BLE001
                et = b""
            if et == b"windows_generic_MSG":
                try:
                    msg = _MSG.from_address(int(message))
                except (TypeError, ValueError):
                    return False, 0
                if msg.message == _WM_HOTKEY and int(msg.hwnd or 0) == self._hwnd:
                    name = self._ids.get(int(msg.wParam or 0))
                    fn = self._handlers.get(name) if name else None
                    if fn is not None:
                        QTimer.singleShot(0, lambda f=fn: self._dispatch(f))
                        return True, 0
        return False, 0
