"""Discover and load USER plugins from a folder, so other people can add channels
without touching the app (DECISIONS D12).

Each `.py` beside the application in plugins/ that defines a `Channel` subclass
is imported and its channel classes are collected. A file that fails to import is
skipped and reported — never crashes startup (the airlock principle, applied to
loading as well as to calls).
"""

from __future__ import annotations

import importlib.util
import importlib
import sys
import threading
import hashlib
import inspect
import os
from pathlib import Path

from .base import Channel
from ..security import redact_text


def application_dir() -> Path:
    """The installed application location, independent of the shell's cwd."""
    if getattr(sys, 'frozen', False):
        executable = Path(sys.executable).resolve()
        if (sys.platform == 'darwin' and executable.parent.name == 'MacOS'
                and executable.parent.parent.name == 'Contents'
                and executable.parents[2].suffix == '.app'):
            return executable.parents[3]
        return executable.parent
    return Path(__file__).resolve().parents[2]


def plugin_directories() -> tuple[Path, ...]:
    """Editable providers first, plus bundled providers in a mounted AppImage."""
    bundled = application_dir() / 'plugins'
    if getattr(sys, 'frozen', False) and sys.platform.startswith('linux'):
        image, mount = os.environ.get('APPIMAGE'), os.environ.get('APPDIR')
        if image and mount:
            try:
                image_path, mount_path = Path(image), Path(mount)
                # Ignore inherited AppImage variables when this executable is
                # not running inside that image's mount/extraction directory.
                if (image_path.is_absolute() and mount_path.is_absolute()
                        and image_path.is_file()
                        and Path(sys.executable).resolve().is_relative_to(mount_path.resolve())):
                    adjacent = image_path.resolve().parent / 'plugins'
                    if adjacent != bundled:
                        return adjacent, bundled
            except (OSError, RuntimeError):
                pass
    return (bundled,)


def _read_only_install(folder: Path) -> bool:
    """The folder cannot be written: it exists read-only, or it does not exist and cannot be created."""
    try:
        if folder.is_dir():
            return not os.access(folder, os.W_OK)
        return not folder.exists() and folder.parent.is_dir() and not os.access(folder.parent, os.W_OK)
    except OSError:
        return False


def user_plugin_folder(config=None) -> Path:
    """Where the user's own providers go: beside the app, unless that folder cannot be written (a
    system-wide install such as a Debian package), then the settings folder, which is also read as the
    legacy profile folder, so a provider dropped there is loaded once. Creates nothing."""
    folder = plugin_directories()[0]
    if _read_only_install(folder):
        if config is not None:
            folder = Path(config.dir) / 'plugins'
        else:
            from ..config import _base_dir
            folder = _base_dir() / 'plugins'
    return folder


def user_plugin_dir(config=None) -> Path:
    """The folder for the user's own providers (see user_plugin_folder), created when missing."""
    folder = user_plugin_folder(config)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # existing read-only installations can still load their plugins
    return folder


_BYTECODE_LOCK = threading.Lock()
_BYTECODE_DEPTH = 0
_BYTECODE_PREV = False


def _redact(config, text: str) -> str:
    if config is not None and hasattr(config, 'redact'):
        return config.redact(text)
    return redact_text(text)


def _import_plugin(name, path=None):
    # Plugins remain plain editable source; never write bytecode into this folder
    # (including when compiled-artifact verification imports the bundled providers).
    global _BYTECODE_DEPTH, _BYTECODE_PREV
    with _BYTECODE_LOCK:
        if _BYTECODE_DEPTH == 0:
            _BYTECODE_PREV = sys.dont_write_bytecode
            sys.dont_write_bytecode = True
        _BYTECODE_DEPTH += 1
    try:
        if path is None:
            return importlib.import_module(name)
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load plugin module from {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
        return module
    finally:
        with _BYTECODE_LOCK:
            _BYTECODE_DEPTH -= 1
            if _BYTECODE_DEPTH == 0:
                sys.dont_write_bytecode = _BYTECODE_PREV


IMPORT_DEADLINE = 15.0     # seconds a plugin file may take to import and construct before it is skipped


def _import_bounded(name, path=None):
    """_import_plugin with a deadline. A plugin whose top-level code blocks (a network call at import time)
    must not keep every service, the built-in ones included, from appearing: it is abandoned on a daemon
    thread and reported, and loading goes on with the next file."""
    box: dict = {}
    abandoned = threading.Event()

    def work():
        try:
            mod = _import_plugin(name, path)
            if abandoned.is_set():
                if sys.modules.get(name) is mod:
                    sys.modules.pop(name, None)
            else:
                box["module"] = mod
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller
            box["error"] = exc
    worker = threading.Thread(target=work, name="plugin-import", daemon=True)
    worker.start()
    worker.join(IMPORT_DEADLINE)
    if worker.is_alive():
        abandoned.set()
        sys.modules.pop(name, None)
        raise TimeoutError(f"did not finish loading within {IMPORT_DEADLINE:g} s and was skipped")
    if "error" in box:
        raise box["error"]
    return box["module"]


def _skip_reason(path: Path) -> str | None:
    """Why a plugin file is not loaded, as a sentence for its author; None when it is a candidate.
    Files starting with an underscore are skipped on purpose and silently (the example template)."""
    if path.name.startswith('_'):
        return ''
    if path.is_symlink():
        return 'skipped: it is a link, not a regular file'
    if not path.is_file():
        return 'skipped: it is not a regular file'
    if not path.stem.isidentifier():
        return ('skipped: the file name must be a valid Python name (letters, digits and underscores, '
                'no hyphens or spaces), for example my_radio.py')
    return None


def load_installed_plugins(package_name) -> tuple[list[type], list[tuple[str, str]]]:
    """Scan the app's plugin directory. Each file is trusted Python code."""
    classes, errors = [], []
    candidates = {}
    for folder in plugin_directories():
        try:
            entries = sorted(folder.glob('*.py'))
        except OSError as exc:
            errors.append((folder.name, redact_text(f'cannot read plugin folder: {type(exc).__name__}: {exc}')))
            continue
        for path in entries:
            reason = _skip_reason(path)
            if reason is not None:
                if reason:
                    errors.append((path.name, reason))
                continue
            candidates.setdefault(path.stem, path)
    for path in candidates.values():
        try:
            module = _import_bounded(package_name + '.' + path.stem, path)
            classes.extend(value for _name, value in inspect.getmembers(module, inspect.isclass)
                           if issubclass(value, Channel) and value is not Channel
                           and value.__module__ == module.__name__)
        except BaseException as exc:
            errors.append((path.name, redact_text(f'{type(exc).__name__}: {exc}')))
    return classes, errors


_TEMPLATE = '''\
# ─────────────────────────────────────────────────────────────────────────────
#  StreamTuner-ng — EXAMPLE channel plugin   (a complete, WORKING reference)
# ─────────────────────────────────────────────────────────────────────────────
#  This reference is installed with the app. To make your
#  own channel:
#
#    1. Copy this file to a new name WITHOUT a leading underscore — e.g.
#       "myradio.py".  Files starting with "_" are skipped on purpose, which is
#       why this template never shows up as a channel itself.
#    2. Rename the class and give it a unique, lowercase `id`.
#    3. Point update_categories() / update_streams() at your own streams.
#    4. Restart StreamTuner-ng. Your channel appears in the sidebar, below the
#       divider with the other streaming services.
#
#  The streams below are real, free, no-login public mounts, so this example
#  actually plays the moment you drop the underscore — swap in your own URLs.
#  (Open this folder any time:  Tools → Open Plugins Folder…)
# ─────────────────────────────────────────────────────────────────────────────
from streamtuner_ng.plugins.base import Channel, make_row


class ExampleRadio(Channel):
    id = "example"               # unique key, lowercase (must not clash with another channel)
    title = "Example Radio"      # the label shown in the sidebar
    description = "A complete, working example plugin — copy it to build your own."
    homepage = "https://somafm.com/"   # right-click a station → Open web goes here
    priority = "standard"       # show the plugin automatically on first launch
    has_search = True            # True = update_streams() honours the toolbar filter
    icon_emoji = "🎧"            # sidebar fallback icon when a station has no favicon

    # Your stations, grouped by category. Edit freely — each entry is (name, url).
    STATIONS = {
        "Ambient": [
            ("Drone Zone",     "https://ice1.somafm.com/dronezone-128-mp3"),
            ("Deep Space One", "https://ice1.somafm.com/deepspaceone-128-mp3"),
        ],
        "Electronic": [
            ("Groove Salad",   "https://ice1.somafm.com/groovesalad-128-mp3"),
            ("Beat Blender",   "https://ice1.somafm.com/beatblender-128-mp3"),
        ],
    }

    # The names shown in the middle "categories" column (kept in this order).
    def update_categories(self):
        return list(self.STATIONS.keys())

    # Return the station rows for the selected category. make_row() needs only
    # title + url; everything else is optional. mpv plays direct URLs, .pls, .m3u.
    def update_streams(self, category, search=None):
        rows = []
        for name, url in self.STATIONS.get(category, []):
            if search and search.lower() not in name.lower():
                continue                     # respect the search box (has_search = True)
            rows.append(make_row(
                title=name,
                url=url,
                genre=category,
                bitrate=128,
                format="audio/mpeg",
                listformat="srv",            # "srv" = a direct stream URL (no .pls/.m3u indirection)
            ))
        return rows
'''


def _template_text() -> str:
    """The example shipped with the app (the full one, with the debugging and local-files notes); the short
    built-in copy only when that file is not installed."""
    try:
        for folder in plugin_directories():
            shipped = folder / "_example.py"
            if shipped.is_file() and not shipped.is_symlink() and shipped.stat().st_size < 65536:
                return shipped.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        pass
    return _TEMPLATE


def _ensure_template(folder: Path) -> None:
    """Create the example only when absent; never replace local edits."""
    try:
        target = folder / "_example.py"
        if not target.exists() and not target.is_symlink():
            target.write_text(_template_text(), encoding="utf-8")
    except Exception:  # noqa: BLE001 — a read-only plugins dir must never crash startup
        pass


def load_user_plugins(config) -> tuple[list[type], list[tuple[str, str]]]:
    """Load legacy profile plugins in addition to the installed plugin directory."""
    classes: list[type] = []
    errors: list[tuple[str, str]] = []
    folder = Path(config.dir) / "plugins"  # preserve existing profile plugins as a legacy location
    try:
        resolved_folder = folder.resolve()
        installed_dirs = {d.resolve() for d in plugin_directories()}
    except OSError:
        resolved_folder = None
        installed_dirs = set()
    if resolved_folder is not None and resolved_folder in installed_dirs:
        return classes, errors

    try:
        entries = sorted(folder.glob("*.py"))
    except OSError as exc:
        errors.append((folder.name, _redact(config, f"cannot read plugin folder: {type(exc).__name__}: {exc}")))
        return classes, errors

    for path in entries:
        reason = _skip_reason(path)
        if reason is not None:
            if reason:
                errors.append((path.name, reason))
            continue
        try:
            namespace = hashlib.sha256(str(path.parent.resolve()).encode()).hexdigest()[:12]
            module = _import_bounded(f"st_userplugin_{namespace}_{path.stem}", path)
            for _name, obj in inspect.getmembers(module, inspect.isclass):
                if (issubclass(obj, Channel) and obj is not Channel
                        and obj.__module__ == module.__name__):
                    classes.append(obj)
        except BaseException as exc:  # noqa: BLE001 — a bad plugin file must not stop startup
            errors.append((path.name, _redact(config, f"{type(exc).__name__}: {exc}")))

    return classes, errors


def register_user_plugins(host, config) -> tuple[int, list[tuple[str, str]]]:
    """Load user plugins and register them with the host. Returns (count, errors).
    A plugin that fails to import or construct is skipped, never crashing startup."""
    _ensure_template(user_plugin_dir(config))
    classes, errors = load_user_plugins(config)
    count = 0
    for cls in classes:
        try:
            host.register(cls(config))
            count += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append((getattr(cls, "id", cls.__name__), _redact(config, f"construct failed: {exc}")))
    return count, errors

