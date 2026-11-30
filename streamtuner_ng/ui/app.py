"""Launch the GUI: build the shared Config / PluginHost / Player, register the
built-in channels, apply the theme, show the window (+ tray)."""

from __future__ import annotations

import sys
import time

from .. import APP_ID, APP_NAME, asset_path
from ..config import Config
from ..player import Player
from ..plugins.channels.bookmarks import Bookmarks
from ..plugins.channels.local import Local
from ..plugins.host import PluginHost


def _clear_ui_caches() -> None:
    """Release cached Qt pixmaps/icons on quit without eagerly importing optional UI modules."""
    for mod_name in ("streamtuner_ng.ui.wallpaper", "streamtuner_ng.ui.tray", "streamtuner_ng.ui.theme"):
        mod = sys.modules.get(mod_name)
        clear = getattr(mod, "clear_caches", None) if mod is not None else None
        if callable(clear):
            try:
                clear()
            except Exception:  # noqa: BLE001
                pass


def run_app() -> int:
    from PySide6.QtWidgets import QApplication

    from PySide6.QtCore import Qt, qInstallMessageHandler

    def _quiet(_mode, _ctx, msg):
        # drop a benign Wayland popup-grab notice; forward everything else to stderr
        if "grabbing the mouse only for popup" in msg:
            return
        if sys.stderr is not None:
            try:
                sys.stderr.write(msg + "\n")
            except OSError:
                pass

    qInstallMessageHandler(_quiet)
    try:
        app = QApplication.instance() or QApplication(sys.argv)
        # Force Fusion on every platform so our stylesheet renders identically. Linux already defaults
        # to Fusion; Windows defaults to its native style, which only partially honours the QSS (e.g. it
        # won't fill the row-selection color across the table) — Fusion fixes that.
        app.setStyle("Fusion")
        app.setApplicationName(APP_NAME)
        app.setApplicationDisplayName(APP_NAME)
        if sys.platform.startswith("linux"):
            app.setDesktopFileName(APP_ID)
        from PySide6.QtGui import QIcon
        app.setWindowIcon(QIcon(asset_path("logo.png")))   # taskbar / title-bar / alt-tab icon
        # Closing an auxiliary window (Song History, dialog) must not quit while MainWindow is hidden in the tray.
        # MainWindow.closeEvent calls QApplication.instance().quit() explicitly.
        app.setQuitOnLastWindowClosed(False)
        # menus snap open instantly (no fade/animate delay — feels much faster)
        app.setEffectEnabled(Qt.UIEffect.UI_AnimateMenu, False)
        app.setEffectEnabled(Qt.UIEffect.UI_FadeMenu, False)

        started = time.monotonic()
        config = Config(defer_cleanup=True)
        config.enable_async_writes()
        host = PluginHost(config)
        host.register(Bookmarks(config))
        host.register(Local(config))

        # Defer libmpv DLL/engine initialization until right after the window paints.
        player = Player(defer_init=True)
        # belt-and-braces: stop audio whenever the app is quitting, however it quits
        app.aboutToQuit.connect(player.stop)
        app.aboutToQuit.connect(player.shutdown)

        from . import theme as _theme_module
        from .theme import app_font, load_user_themes, palette, stylesheet
        app.aboutToQuit.connect(_clear_ui_caches)

        _theme_errors = load_user_themes(config)       # register any user themes/*.json before we apply one
        _mode = config.get("theme", "dark")
        _theme_notes = [f"Theme file {name} was not loaded: {reason}" for name, reason in _theme_errors[:3]]
        if _mode not in _theme_module.THEMES:
            _theme_notes.append(f"The saved theme \"{_mode}\" was not found, so Dark is used")
        _ffam, _fpx = app_font(config)         # app-wide font (Segoe UI default on Windows; user-settable)
        _font = app.font()
        app._streamtuner_default_font_family = _font.family()
        if _ffam:
            _font.setFamily(_ffam)
        _font.setPixelSize(_fpx)
        app.setFont(_font)
        app.setPalette(palette(_mode))         # so the OS palette (e.g. Windows dark mode) can't bleed in
        app.setStyleSheet(stylesheet(_mode, font_family=_ffam, font_px=_fpx))
        app._streamtuner_appearance_key = (_mode, False, _ffam, _fpx)

        from .worker import set_io_threads
        set_io_threads(int(config.get("io_threads", 4)))   # apply the saved icon-fetch concurrency

        from .mainwindow import MainWindow
        win = MainWindow(config, host, player, defer_media_keys=True)
        win.destroyed.connect(app.quit)   # fallback if win is destroyed without running closeEvent

        win.show()
        win._startup_timings = {"shell_seconds": time.monotonic() - started}
        win._list_message("Loading services…")
        import threading
        from PySide6.QtCore import QTimer
        boot_cancel = threading.Event()
        app.aboutToQuit.connect(boot_cancel.set)

        if _theme_notes:
            # said once the first lists have taken the status line; parented to win so early close cancels it
            theme_note_timer = QTimer(win)
            theme_note_timer.setSingleShot(True)

            def _show_theme_notes():
                if not win._closing:
                    win.statusBar().showMessage("  ·  ".join(_theme_notes)[:600], 30000)

            theme_note_timer.timeout.connect(_show_theme_notes)
            app.aboutToQuit.connect(theme_note_timer.stop)
            theme_note_timer.start(3000)

        from .worker import run_io, run_playback

        # An AppImage installs nothing by itself: give it a launcher entry and icon for this user (no-op elsewhere).
        def _integrate_appimage():
            from ..desktopentry import integrate_appimage
            return integrate_appimage(config, asset_path("logo.png"))

        def _desktop_note(result):
            text = f"{type(result).__name__}: {result}" if isinstance(result, BaseException) else str(result)
            if text.startswith(("failed", "skipped")) or "removed" in text:
                if sys.stderr is not None:
                    try:
                        sys.stderr.write("desktop integration: " + text + "\n")     # visible from a terminal
                    except OSError:
                        pass

        def discover():
            from ..plugins.channels import discover_builtin_channels
            classes, errors = discover_builtin_channels()
            staged = PluginHost(config)
            for cls in classes:
                if cls.id in ("bookmarks", "local"):
                    continue
                try:
                    staged.register(cls(config))
                except BaseException as exc:
                    errors.append((getattr(cls, "id", cls.__name__), config.redact(str(exc))))
            from ..plugins.loader import register_user_plugins
            _count, legacy_errors = register_user_plugins(staged, config)
            return list(staged.channels.values()), list(errors) + legacy_errors

        def _after_icon_migration(*_):
            if win._closing or boot_cancel.is_set():
                return
            try:
                win.table.viewport().update()
            except RuntimeError:
                pass

        def ready(result):
            if win._closing or boot_cancel.is_set():
                return
            if isinstance(result, BaseException):
                win._list_message("Service discovery failed: " + config.redact(result))
                return
            channels, errors = result
            for channel in channels:
                try:
                    host.register(channel)
                except (ValueError, TypeError) as exc:
                    errors.append((channel.id, config.redact(exc)))
            host.load_errors = errors
            win._populate_channels()
            win._rebuild_channels_menu()
            win._load_channel_favicons()
            win._startup_timings["services_seconds"] = time.monotonic() - started
            if errors:
                win._list_message(f"{len(channels)} services loaded; {len(errors)} plugin(s) could not load")
                win._list_notice.setToolTip("\n".join(f"{name}: {error}" for name, error in errors))
            elif not win.model.rowCount():
                win._list_message(win._empty_message(win.current_channel, win.current_category))
            # Legacy icon conversion is optional maintenance after first paint.
            def _migrate_icons():
                from ..favicons import migrate_ico_to_png
                return migrate_ico_to_png(config)
            run_io(_migrate_icons, _after_icon_migration, cancelled=boot_cancel)

        def _after_first_paint():
            if win._closing or boot_cancel.is_set():
                return
            # Start heavy native/IO work on background threads first so they overlap with tray setup.
            run_playback(player.initialize, win._on_player_ready, cancelled=boot_cancel)
            run_io(discover, ready, cancelled=boot_cancel)
            run_io(config.cleanup_stale_temp_files, lambda *_: None, cancelled=boot_cancel)
            run_io(_integrate_appimage, _desktop_note, cancelled=boot_cancel)
            run_io(win._song_history.ensure_loaded, lambda *_: None, cancelled=boot_cancel)
            from .tray import build_tray
            win._tray = build_tray(win, host, player)   # keep a ref so it isn't GC'd
            win._setup_media_keys()

        QTimer.singleShot(0, _after_first_paint)
        rc = app.exec()
        from . import worker as _worker_module
        _worker_module.drain_cache()
        getattr(_worker_module, "drain_credentials", lambda: None)()
        getattr(_worker_module, "shutdown_pools", lambda: None)()
        config.flush_writes()
        player.shutdown()
        return rc
    finally:
        qInstallMessageHandler(None)
