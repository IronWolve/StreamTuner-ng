"""Config + cache + state — the single store the whole app reads/writes.

Layout mirrors st2 but under our own dir (XDG on Linux, %APPDATA% on Windows):

    ~/.config/streamtuner-ng/settings.json     app config + plugin_state + options
    ~/.config/streamtuner-ng/cache/<chan>.json per-channel station cache
    ~/.config/streamtuner-ng/bookmarks.json    favourites + history
    ~/.config/streamtuner-ng/local.json        the Local channel's own streams
    ~/.config/streamtuner-ng/icons/            fetched+cached favicons (never bundled)

Deliberately Qt-free so the core stays headless-testable.
"""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from . import APP_ID
from .security import (
    MAX_CACHE_BYTES, MAX_CACHE_DISK_BYTES, MAX_CACHE_FILES, MAX_ROWS, MAX_STORE_BYTES,
    is_secret_key, redact_text, scrub_data, station_rows, tokenized_url, valid_id,
)

_ENCODE_STR = json.encoder.encode_basestring
_COMPACT_ENCODE = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode
_PLAIN_ENCODER = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
_INDENT2_ENCODER = json.JSONEncoder(indent=2, ensure_ascii=False, allow_nan=False)
_CACHE_DIGEST_RE = re.compile(r"[a-f0-9]{16}")
_WIN_RETRY_DELAYS = (0.01, 0.02, 0.04, 0.08, 0.12)
_DICT_STORES = frozenset(("settings", "bookmarks", "local", "secrets", "song_history"))


class _OversizedStoreError(Exception):
    """Raised internally when a store file grows past the size limit during read."""


def _invalid_constant(value):
    raise ValueError("Non-finite JSON number is not allowed")


def _replace_file(src: str | Path, dst: Path) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows sharing locks."""
    for delay in (*_WIN_RETRY_DELAYS, None):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            retryable = winerror in (5, 32, 33) or (os.name == "nt" and isinstance(exc, PermissionError))
            if not retryable or delay is None:
                raise
            time.sleep(delay)


def _format_indent2_dict(data: dict, pad: str) -> str:
    """Fast pretty-JSON (indent=2) dict formatter, byte-identical to ``json.dumps``."""
    if not data:
        return "{}"
    if len(pad) >= 40:
        return _INDENT2_ENCODER.encode(data).replace("\n", "\n" + pad)
    inner_pad = pad + "  "
    parts = []
    for key, value in data.items():
        if type(key) is not str:
            return _INDENT2_ENCODER.encode(data).replace("\n", "\n" + pad)
        vtype = type(value)
        if vtype is str:
            rendered = _ENCODE_STR(value)
        elif vtype is int:
            rendered = str(value)
        elif vtype is bool:
            rendered = "true" if value else "false"
        elif value is None:
            rendered = "null"
        elif vtype is float:
            if not math.isfinite(value):
                raise ValueError("Out of range float values are not JSON compliant")
            rendered = repr(value)
        elif vtype is dict:
            rendered = _format_indent2_dict(value, inner_pad)
        else:
            rendered = _INDENT2_ENCODER.encode(value).replace("\n", "\n" + inner_pad)
        parts.append(f"{inner_pad}{_ENCODE_STR(key)}: {rendered}")
    return "{\n" + ",\n".join(parts) + f"\n{pad}}}"


def _base_dir() -> Path:
    """XDG config dir on Linux/mac, %APPDATA% on Windows, with sane fallbacks."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and Path(xdg).is_absolute():
        base = Path(xdg)
    else:
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata and Path(appdata).is_absolute() else Path.home() / ".config"
    return base / APP_ID


class Config:
    """Loads/saves JSON files under the app dir. One instance shared app-wide."""

    def __init__(self, base: Path | None = None, *, store_max_bytes: int = MAX_STORE_BYTES,
                 cache_max_bytes: int = MAX_CACHE_BYTES,
                 cache_disk_max_bytes: int = MAX_CACHE_DISK_BYTES,
                 cache_max_files: int = MAX_CACHE_FILES,
                 defer_cleanup: bool = False):
        self.dir = Path(base or _base_dir()).resolve()
        self._write_lock = threading.RLock()
        self._icon_lock = threading.RLock()
        self._icon_generation = 0
        self._invalid_files: set[Path] = set()
        self._protected_files: set[Path] = set()
        self._store_max_bytes = int(store_max_bytes)
        self._cache_max_bytes = int(cache_max_bytes)
        self._cache_disk_max_bytes = int(cache_disk_max_bytes)
        self._cache_max_files = int(cache_max_files)
        self._async_writes = False
        self._write_condition = threading.Condition(threading.RLock())
        self._pending_writes: OrderedDict[str, tuple[int, Any]] = OrderedDict()
        self._latest_snapshots: dict[str, tuple[int, Any]] = {}
        self._write_errors: list[str] = []
        self._failed_writes: dict[str, str] = {}
        self._write_sequence = 0
        self._write_active = False
        self._write_thread: threading.Thread | None = None
        self._last_saved_settings: dict[str, Any] | None = None
        self.cache_dir = self.dir / "cache"
        self.icon_dir = self.dir / "icons"
        for d in (self.dir, self.cache_dir, self.icon_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        # keep favicon/cache dirs out of backups, like st2 did
        (self.icon_dir / ".nobackup").touch(exist_ok=True)
        if not defer_cleanup:
            self._remove_stale_temp_files()
        loaded = self.load("settings")
        self.settings: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
        if isinstance(loaded, dict):
            self._last_saved_settings = copy.deepcopy(self.settings)
        from .secrets import SecretStore
        self.secrets = SecretStore(self)
        with self.secrets._state_lock:
            self._declared_secrets = set(self.secrets.values) | set(self.secrets.keyring_keys)
        migrated = False
        for key, value in list(self.settings.items()):
            if is_secret_key(key) and isinstance(value, str):
                if not valid_id(key):
                    del self.settings[key]
                    migrated = True
                    continue
                if self.secrets.contains(key):
                    del self.settings[key]
                    migrated = True
                    continue
                try:
                    self.secrets.set(key, value)
                except (OSError, ValueError):
                    continue
                del self.settings[key]
                migrated = True
        if migrated:
            self._last_saved_settings = None
            try:
                self.save_settings()
            except (OSError, ValueError):
                pass

    # ---- generic JSON load/save (atomic write: temp + replace) ----
    def _path(self, name: str) -> Path:
        if not valid_id(name):
            raise ValueError("Invalid data file name")
        return self.dir / f"{name}.json"

    def _protect_file(self, path: Path, message: str, *, failed_name: str | None = None) -> None:
        with self._write_condition:
            self._protected_files.add(path)
        self._record_write_error(message, failed_name=failed_name)

    def _mark_invalid_file(self, path: Path) -> None:
        with self._write_condition:
            self._invalid_files.add(path)

    def _read_store_text(self, p: Path) -> str:
        delays = (0.025, 0.025, 0.025) if os.name == "nt" else ()
        for attempt in range(len(delays) + 1):
            try:
                with p.open("rb") as f:
                    raw = f.read(self._store_max_bytes + 1)
                break
            except OSError as exc:
                winerror = getattr(exc, "winerror", None)
                retryable = winerror in (5, 32, 33) or (os.name == "nt" and isinstance(exc, PermissionError))
                if not retryable or attempt >= len(delays):
                    raise
                time.sleep(delays[attempt])
        if len(raw) > self._store_max_bytes:
            raise _OversizedStoreError()
        return raw.decode("utf-8")

    def load(self, name: str) -> Any:
        p = self._path(name)
        with self._write_condition:
            if p in self._protected_files:
                return None
            snapshot = self._latest_snapshots.get(name)
        if snapshot is not None:
            # Snapshots are immutable: detach outside the queue lock so a large
            # export cannot block new UI saves or the persistence worker.
            value = copy.deepcopy(snapshot[1])
            if isinstance(value, dict):
                for key, item in tuple(value.items()):
                    if isinstance(item, tuple):
                        value[key] = list(item)
            return value
        try:
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    return None
                self._protect_file(
                    p,
                    f"{name}.json could not be read ({type(exc).__name__}: {exc}); "
                    "the original file was preserved and not loaded.",
                    failed_name=name,
                )
                return None
            if stat.S_ISLNK(st.st_mode):
                self._protect_file(
                    p,
                    f"{name}.json is a symbolic link; it was preserved and not loaded.",
                    failed_name=name,
                )
                return None
            if stat.S_ISDIR(st.st_mode):
                return None
            if not stat.S_ISREG(st.st_mode):
                self._protect_file(
                    p,
                    f"{name}.json is not a regular file; it was preserved and not loaded.",
                    failed_name=name,
                )
                return None
            if st.st_size > self._store_max_bytes:
                self._protect_file(
                    p,
                    f"{name}.json exceeds the supported {self._store_max_bytes}-byte store limit; "
                    "the original file was preserved and not loaded.",
                    failed_name=name,
                )
                return None
            text = self._read_store_text(p)
            value = json.loads(text, parse_constant=_invalid_constant)
            if name in _DICT_STORES and not isinstance(value, dict):
                self._mark_invalid_file(p)
                return None
            if name in ("bookmarks", "local"):
                row_keys = ("favourite", "history") if name == "bookmarks" else ("stations",)
                if any(key in value and not isinstance(value[key], list) for key in row_keys):
                    self._protect_file(
                        p,
                        f"{name}.json has an invalid saved-list format; "
                        "the original file was preserved and not loaded.",
                        failed_name=name,
                    )
                    return None
                rows = tuple(value.get(key, []) for key in row_keys)
                if any(isinstance(group, list) and len(group) > MAX_ROWS for group in rows):
                    self._protect_file(
                        p,
                        f"{name}.json contains more than {MAX_ROWS:,} rows in a saved list; "
                        "the original file was preserved and not loaded.",
                        failed_name=name,
                    )
                    return None
            if name in ("bookmarks", "local") and "prem" in text.lower():
                value, changed = self._migrate_legacy_urls(value)
                if changed:
                    try:
                        self.save(name, value)
                    except (OSError, ValueError) as exc:
                        self._protect_file(
                            p,
                            f"{name}.json migration failed; the original file was preserved: "
                            f"{type(exc).__name__}: {exc}",
                            failed_name=name,
                        )
                        return None
            return value
        except _OversizedStoreError:
            self._protect_file(
                p,
                f"{name}.json exceeds the supported {self._store_max_bytes}-byte store limit; "
                "the original file was preserved and not loaded.",
                failed_name=name,
            )
            return None
        except (ValueError, RecursionError, UnicodeError):
            self._mark_invalid_file(p)
            return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                return None
            self._protect_file(
                p,
                f"{name}.json could not be read ({type(exc).__name__}: {exc}); "
                "the original file was preserved and not loaded.",
                failed_name=name,
            )
            return None

    @staticmethod
    def _migrate_legacy_urls(value, depth=0):
        if depth > 20:
            return value, False
        changed = False
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                if key == "url" and isinstance(item, str):
                    replacement = tokenized_url(item)
                    out[key] = replacement
                    changed |= replacement != item
                else:
                    out[key], nested = Config._migrate_legacy_urls(item, depth + 1)
                    changed |= nested
            return out, changed
        if isinstance(value, list):
            out = []
            for item in value:
                replacement, nested = Config._migrate_legacy_urls(item, depth + 1)
                out.append(replacement)
                changed |= nested
            return out, changed
        return value, False

    def _redaction_values(self, *, load_keyring: bool = False) -> tuple[str, ...]:
        store = getattr(self, "secrets", None)
        if store is None:
            return ()
        return store.redaction_values(load_keyring=load_keyring)

    def _record_write_error(self, message: str, *, failed_name: str | None = None) -> None:
        secrets = self._redaction_values()
        message = redact_text(message, secrets)
        with self._write_condition:
            message = message[:2048]
            self._write_errors.append(message)
            if failed_name:
                self._failed_writes[failed_name] = message

    STALE_TEMP_SECONDS = 600

    def cleanup_stale_temp_files(self) -> None:
        """Remove abandoned ``tmp*.tmp`` files older than ``STALE_TEMP_SECONDS`` (safe to run off the UI thread)."""
        self._remove_stale_temp_files()

    def _remove_stale_temp_files(self) -> None:
        """A save cut short (killed app, power loss) leaves its half-written ``tmp*.tmp`` file behind, and big
        cache files make those large. Remove the ones this app made, in its own folders, once they are old."""
        cutoff = time.time() - self.STALE_TEMP_SECONDS
        for folder in (self.dir, self.cache_dir):
            for path in folder.glob("tmp*.tmp"):
                try:
                    if path.is_file() and not path.is_symlink() and path.stat().st_mtime < cutoff:
                        path.unlink()
                except OSError:
                    pass

    _CHUNK_ROWS = 500

    @classmethod
    def _json_chunks(cls, data: Any, indent: int | None):
        """The JSON text of ``data`` in pieces. A saved list is written a few hundred rows at a time through
        compiled string encoding so 50,000+ rows serialize in bounded batches."""
        if not isinstance(data, dict) or (indent is not None and indent != 2):
            yield from json.JSONEncoder(indent=indent, ensure_ascii=False, allow_nan=False).iterencode(data)
            return
        if indent == 2:
            if not all(type(k) is str for k in data):
                yield from _INDENT2_ENCODER.iterencode(data)
                return
            if not data:
                yield "{}"
                return
            yield "{\n"
            for number, (key, value) in enumerate(data.items()):
                prefix = ",\n  " if number else "  "
                key_json = _ENCODE_STR(key)
                if isinstance(value, (list, tuple)) and len(value) > cls._CHUNK_ROWS:
                    yield prefix + key_json + ": [\n"
                    for start in range(0, len(value), cls._CHUNK_ROWS):
                        chunk_items = value[start:start + cls._CHUNK_ROWS]
                        rendered = [
                            _format_indent2_dict(item, "    ") if type(item) is dict
                            else _INDENT2_ENCODER.encode(item).replace("\n", "\n    ")
                            for item in chunk_items
                        ]
                        yield (",\n    " if start else "    ") + ",\n    ".join(rendered)
                    yield "\n  ]"
                else:
                    val_text = (
                        _format_indent2_dict(value, "  ") if type(value) is dict
                        else _INDENT2_ENCODER.encode(value).replace("\n", "\n  ")
                    )
                    yield prefix + key_json + ": " + val_text
            yield "\n}"
            return
        if not data:
            yield "{}"
            return
        yield "{"
        for number, (key, value) in enumerate(data.items()):
            yield ("," if number else "") + _PLAIN_ENCODER.encode(str(key)) + ":"
            if isinstance(value, (list, tuple)) and len(value) > cls._CHUNK_ROWS:
                yield "["
                for start in range(0, len(value), cls._CHUNK_ROWS):
                    piece = _PLAIN_ENCODER.encode(value[start:start + cls._CHUNK_ROWS])
                    yield ("," if start else "") + piece[1:-1]
                yield "]"
            else:
                yield _PLAIN_ENCODER.encode(value)
        yield "}"

    def _write_json(self, p: Path, data: Any, indent: int | None = None,
                    max_bytes: int | None = None, sync: bool = True) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        limit = self._store_max_bytes if max_bytes is None else int(max_bytes)
        if limit <= 0:
            raise ValueError("A positive JSON file limit is required")
        fd, tmp = tempfile.mkstemp(dir=p.parent, suffix=".tmp")
        written = 0
        try:
            try:
                f = os.fdopen(fd, "wb")
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            with f:
                for chunk in self._json_chunks(data, indent):
                    encoded = chunk.encode("utf-8")
                    written += len(encoded)
                    if written > limit:
                        raise ValueError(f"JSON file exceeds the supported {limit}-byte limit")
                    f.write(encoded)
                f.flush()
                if sync:
                    os.fsync(f.fileno())
            if os.name == "nt" and p.name == "secrets.json" and isinstance(data, dict) and data.get("values"):
                from .secrets import restrict_windows_owner_only
                restrict_windows_owner_only(Path(tmp))
            with self._write_lock:
                with self._write_condition:
                    protected = p in self._protected_files
                    invalid = p in self._invalid_files
                if p.is_symlink():
                    raise OSError("Refusing to overwrite a symlinked data file")
                if protected:
                    raise OSError("Refusing to overwrite an unreadable preserved data file")
                if invalid and p.exists():
                    backup = p.with_name(f"{p.stem}.invalid-{time.time_ns()}.json")
                    p.rename(backup)
                    try:
                        backup.chmod(0o600)
                    except OSError:
                        pass
                    with self._write_condition:
                        self._invalid_files.discard(p)
                _replace_file(tmp, p)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass

    def save(self, name: str, data: Any) -> bool:
        path = self._path(name)
        if name in ("bookmarks", "local") and isinstance(data, dict):
            groups = (data.get("favourite", []), data.get("history", [])) if name == "bookmarks" else (data.get("stations", []),)
            if any(isinstance(rows, list) and len(rows) > MAX_ROWS for rows in groups):
                message = f"{name} supports at most {MAX_ROWS:,} rows per saved list"
                self._record_write_error(message, failed_name=name)
                raise ValueError(message)
        with self._write_condition:
            if path in self._protected_files:
                message = f"{name}.json is unreadable and was preserved; refusing to replace it."
                self._write_errors.append(message)
                self._failed_writes[name] = message
                raise OSError(message)
            asynchronous = self._async_writes
        if not asynchronous:
            try:
                self._write_json(path, data, indent=2)
            except Exception as exc:
                if name == "settings":
                    with self._write_condition:
                        self._last_saved_settings = None
                self._record_write_error(
                    f"{name}.json save failed: {type(exc).__name__}: {exc}", failed_name=name
                )
                raise
            with self._write_condition:
                self._failed_writes.pop(name, None)
                if name == "settings" and isinstance(data, dict):
                    self._last_saved_settings = copy.deepcopy(data)
            return True
        # Detach from mutable caller-owned lists/dicts before returning. The
        # writer may coalesce this snapshot with a newer save of the same file.
        try:
            snapshot = copy.deepcopy(data)
        except Exception as exc:
            self._record_write_error(
                f"{name}.json snapshot failed: {type(exc).__name__}: {exc}", failed_name=name
            )
            raise
        self._enqueue_snapshot(name, snapshot)
        return True

    def save_shared(self, name: str, data: dict) -> bool:
        """Save a store whose entries are never changed once added (the song history), sharing the entry
        dicts with the queued write instead of deep-copying all of them on the caller's thread: with a long
        history that copy took hundreds of milliseconds at every new song."""
        if not isinstance(data, dict):
            return self.save(name, data)
        path = self._path(name)
        with self._write_condition:
            if path in self._protected_files:
                message = f"{name}.json is unreadable and was preserved; refusing to replace it."
                self._write_errors.append(message)
                self._failed_writes[name] = message
                raise OSError(message)
            asynchronous = self._async_writes
        if not asynchronous:
            try:
                self._write_json(path, data, indent=2)
            except Exception as exc:
                self._record_write_error(f"{name}.json save failed: {type(exc).__name__}: {exc}", failed_name=name)
                raise
            with self._write_condition:
                self._failed_writes.pop(name, None)
            return True
        snapshot = {key: tuple(value) if isinstance(value, list) else copy.deepcopy(value) for key, value in data.items()}
        self._enqueue_snapshot(name, snapshot)
        return True

    def save_station_snapshot(self, name: str, data: dict) -> bool:
        """Save Favorites/Local copy-on-write rows without deep-copying every row.

        These channel stores replace lists and row dicts on mutation; they never
        modify a row already handed to this API. Tuple roots keep queued lists
        stable while sharing the immutable normalized row dictionaries.
        """
        if name not in ("bookmarks", "local") or not isinstance(data, dict):
            return self.save(name, data)
        path = self._path(name)
        groups = (data.get("favourite", []), data.get("history", [])) if name == "bookmarks" else (data.get("stations", []),)
        if any(isinstance(rows, list) and len(rows) > MAX_ROWS for rows in groups):
            message = f"{name} supports at most {MAX_ROWS:,} rows per saved list"
            self._record_write_error(message, failed_name=name)
            raise ValueError(message)
        with self._write_condition:
            if path in self._protected_files:
                message = f"{name}.json is unreadable and was preserved; refusing to replace it."
                self._write_errors.append(message)
                self._failed_writes[name] = message
                raise OSError(message)
            asynchronous = self._async_writes
        if not asynchronous:
            try:
                self._write_json(path, data, indent=2)
            except Exception as exc:
                self._record_write_error(
                    f"{name}.json save failed: {type(exc).__name__}: {exc}", failed_name=name
                )
                raise
            with self._write_condition:
                self._failed_writes.pop(name, None)
            return True
        snapshot = {
            key: tuple(value) if isinstance(value, list) else copy.deepcopy(value)
            for key, value in data.items()
        }
        self._enqueue_snapshot(name, snapshot)
        return True

    def _enqueue_snapshot_locked(self, name: str, snapshot: Any) -> None:
        self._write_sequence += 1
        item = (self._write_sequence, snapshot)
        self._pending_writes[name] = item
        self._pending_writes.move_to_end(name)
        self._latest_snapshots[name] = item
        if self._write_thread is None:
            self._write_thread = threading.Thread(
                target=self._write_loop, name="config-writer", daemon=True
            )
            self._write_thread.start()
        self._write_condition.notify_all()

    def _enqueue_snapshot(self, name: str, snapshot: Any) -> None:
        with self._write_condition:
            self._enqueue_snapshot_locked(name, snapshot)

    @property
    def store_max_bytes(self) -> int:
        return self._store_max_bytes

    def assert_store_writable(self, name: str) -> None:
        path = self._path(name)
        with self._write_condition:
            if path in self._protected_files:
                message = f"{name}.json is preserved and unreadable; refusing to replace it."
                self._write_errors.append(message)
                self._failed_writes[name] = message
                raise OSError(message)

    @staticmethod
    def row_size_budget(row: dict) -> int:
        """Conservative pretty-JSON size for one normalized station row."""
        compact = _COMPACT_ENCODE(row).encode("utf-8")
        # The station schema contains only scalar fields. 512 bytes covers
        # indentation, separators, and row placement in the supported format.
        return len(compact) + 512

    def preflight_station_lists(self, name: str, lists: dict[str, list]) -> int:
        """Check cumulative rows and a conservative file-size bound before mutation."""
        self.assert_store_writable(name)
        estimate = self.estimate_station_lists(name, lists)
        if estimate > self._store_max_bytes:
            raise ValueError(
                f"{name} would exceed the supported {self._store_max_bytes:,}-byte storage limit"
            )
        return estimate

    def estimate_station_lists(self, name: str, lists: dict[str, list]) -> int:
        """Conservative byte budget without asserting the existing file is writable."""
        estimate = 4096
        for rows in lists.values():
            if not isinstance(rows, list) or len(rows) > MAX_ROWS:
                raise ValueError(f"{name} supports at most {MAX_ROWS:,} rows per list")
            estimate += sum(self.row_size_budget(row) for row in rows)
        return estimate

    def enable_async_writes(self) -> None:
        """Route subsequent durable JSON saves through one ordered writer."""
        with self._write_condition:
            self._async_writes = True

    def _write_loop(self) -> None:
        while True:
            with self._write_condition:
                self._write_condition.wait_for(lambda: bool(self._pending_writes))
                name, (sequence, snapshot) = self._pending_writes.popitem(last=False)
                self._write_active = True
            try:
                self._write_json(self._path(name), snapshot, indent=2)
            except Exception as exc:
                secrets = self._redaction_values()
                message = redact_text(f"{name}.json save failed: {type(exc).__name__}: {exc}", secrets)[:2048]
                with self._write_condition:
                    self._write_errors.append(message)
                    self._failed_writes[name] = message
                    if name == "settings":
                        self._last_saved_settings = None
            else:
                with self._write_condition:
                    if self._latest_snapshots.get(name, (None,))[0] == sequence:
                        self._latest_snapshots.pop(name, None)
                    self._failed_writes.pop(name, None)
                    if name == "settings" and isinstance(snapshot, dict):
                        self._last_saved_settings = snapshot
            finally:
                with self._write_condition:
                    self._write_active = False
                    self._write_condition.notify_all()

    @property
    def has_pending_writes(self) -> bool:
        with self._write_condition:
            return bool(self._pending_writes or self._write_active)

    @property
    def has_write_failures(self) -> bool:
        with self._write_condition:
            return bool(self._failed_writes)

    @property
    def has_unsaved_writes(self) -> bool:
        """True only for queued work or a failed latest snapshot still held in memory."""
        with self._write_condition:
            failed_snapshots = any(name in self._latest_snapshots for name in self._failed_writes)
            return bool(self._pending_writes or self._write_active or failed_snapshots)

    def take_write_errors(self) -> list[str]:
        """Return and clear new storage errors; failure state remains until a retry succeeds."""
        with self._write_condition:
            errors, self._write_errors = self._write_errors, []
            return errors

    def flush_writes(self, timeout: float = 5.0) -> bool:
        """Wait for queued saves; preserved unreadable originals do not block shutdown."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._write_condition:
            complete = self._write_condition.wait_for(
                lambda: not self._pending_writes and not self._write_active,
                max(0.0, deadline - time.monotonic()),
            )
            failed_snapshots = any(name in self._latest_snapshots for name in self._failed_writes)
            return bool(complete and not failed_snapshots)

    def retry_failed_writes(self) -> int:
        """Requeue failed latest snapshots, excluding preserved unreadable originals."""
        queued = 0
        with self._write_condition:
            for name, message in list(self._failed_writes.items()):
                path = self._path(name)
                snapshot = self._latest_snapshots.get(name)
                if snapshot is None or path in self._protected_files:
                    continue
                self._pending_writes[name] = snapshot
                self._pending_writes.move_to_end(name)
                queued += 1
            if queued:
                if self._write_thread is None:
                    self._write_thread = threading.Thread(
                        target=self._write_loop, name="config-writer", daemon=True
                    )
                    self._write_thread.start()
                self._write_condition.notify_all()
        return queued

    def settings_snapshot(self) -> dict:
        """Return detached settings for consistent comparisons outside the lock."""
        with self._write_lock:
            return copy.deepcopy(self.settings)

    def save_settings(self) -> None:
        path = self._path("settings")
        with self._write_lock:
            with self._write_condition:
                if path in self._protected_files:
                    message = "settings.json is unreadable and was preserved; refusing to replace it."
                    self._write_errors.append(message)
                    self._failed_writes["settings"] = message
                    raise OSError(message)
                unchanged = (
                    path not in self._invalid_files
                    and "settings" not in self._pending_writes
                    and "settings" not in self._failed_writes
                    and "settings" not in self._latest_snapshots
                    and self._last_saved_settings is not None
                    and self._last_saved_settings == self.settings
                )
                if unchanged:
                    return
            snapshot = copy.deepcopy(self.settings)
            with self._write_condition:
                if self._async_writes:
                    self._enqueue_snapshot_locked("settings", snapshot)
                    return
            try:
                self._write_json(path, snapshot, indent=2)
            except Exception as exc:
                with self._write_condition:
                    self._last_saved_settings = None
                self._record_write_error(
                    f"settings.json save failed: {type(exc).__name__}: {exc}", failed_name="settings"
                )
                raise
            with self._write_condition:
                self._failed_writes.pop("settings", None)
                self._last_saved_settings = snapshot

    # ---- per-(channel, category) station-list cache on disk (so relaunch is instant) ----
    def _cache_path(self, cid: str, cat: str) -> Path:
        if not valid_id(cid) or not isinstance(cat, str):
            raise ValueError("Invalid cache identifier")
        key = hashlib.sha1(cat.encode("utf-8")).hexdigest()[:16]
        return self.cache_dir / f"{cid}__{key}.json"

    @staticmethod
    def _cache_rows(cat: str, rows, *, local: bool = False):
        if cat == "__categories__":
            if not isinstance(rows, list):
                return []
            return list(dict.fromkeys(item[:256] for item in rows[:MAX_ROWS]
                                      if isinstance(item, str) and item.strip()))
        return station_rows(rows, local=local)

    def _cache_entries(self, cid: str | None = None) -> list[tuple[Path, os.stat_result]]:
        entries: list[tuple[Path, os.stat_result]] = []
        try:
            with os.scandir(self.cache_dir) as it:
                for entry in it:
                    name = entry.name
                    if not name.endswith(".json"):
                        continue
                    stem, sep, digest = name[:-5].rpartition("__")
                    if not sep or not valid_id(stem) or not _CACHE_DIGEST_RE.fullmatch(digest):
                        continue
                    if cid is not None and stem != cid:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    entries.append((Path(entry.path), st))
        except OSError:
            pass
        return entries

    def _cache_files(self, cid: str | None = None) -> list[Path]:
        return [path for path, _st in self._cache_entries(cid=cid)]

    def cache_index(self) -> list[tuple[str, str, float]]:
        """[(feed id, list name, age in seconds)] of every saved list, read from each file's header only
        (the rows are never loaded). The category list of a feed is reported as ``__categories__``."""
        found = []
        now = time.time()
        for path in self._cache_files():
            try:
                with path.open("rb") as f:
                    head = f.read(4096).decode("utf-8", "ignore")
                cut = head.find('"rows"')
                if cut < 0:
                    continue
                meta = json.loads(head[:cut].rstrip().rstrip(",") + "}", parse_constant=_invalid_constant)
                if not isinstance(meta, dict):
                    continue
                cid, cat = meta.get("cid"), meta.get("cat")
                ts = meta.get("ts", 0)
                if not (isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts)):
                    continue
                if isinstance(cid, str) and isinstance(cat, str) and valid_id(cid) and cid == path.stem.rpartition("__")[0]:
                    found.append((cid, cat, max(0.0, now - float(ts))))
            except (OSError, ValueError, TypeError):
                continue
        return found

    def _trim_cache_disk(self, protect: Path | None = None) -> None:
        """Bound only files matching this app's generated channel-cache names."""
        sized = []
        total = 0
        for path, st in self._cache_entries():
            size = st.st_size
            total += size
            sized.append((st.st_mtime_ns, path, size))
        count = len(sized)
        for _modified, path, size in sorted(sized):
            if total <= self._cache_disk_max_bytes and count <= self._cache_max_files:
                break
            if path == protect:
                continue
            try:
                path.unlink()
                total -= size
                count -= 1
            except OSError as exc:
                self._record_write_error(f"Cache cleanup failed: {type(exc).__name__}: {exc}")

    def cache_save(self, cid: str, cat: str, rows: list, trusted: bool = False, *, local: bool = False) -> bool:
        """Write one list to the disk cache. ``trusted`` rows already went through the plugin host's checks, so
        they are not checked a second time (that was half of a big list's save time). A cache file is rebuilt
        from the network if it is ever damaged, so it is not forced to disk with fsync."""
        try:
            path = self._cache_path(cid, cat)
            rows = list(rows) if trusted and cat != "__categories__" and isinstance(rows, list) else self._cache_rows(cat, rows, local=local)
            self._write_json(path,
                             {"cid": cid, "cat": cat, "ts": time.time(), "rows": rows},
                             max_bytes=self._cache_max_bytes, sync=False)
            self._trim_cache_disk(protect=path)
            return True
        except (OSError, TypeError, ValueError) as exc:
            self._record_write_error(f"Cache save for {cid} failed: {type(exc).__name__}: {exc}")
            return False

    def cache_load(self, cid: str, cat: str, *, local: bool = False):
        """Return (rows, age_seconds) from disk, or None if missing/unreadable."""
        try:
            path = self._cache_path(cid, cat)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > self._cache_max_bytes:
                return None
            text = path.read_text(encoding="utf-8")
            d = json.loads(text, parse_constant=_invalid_constant)
            if not isinstance(d, dict):
                return None
            changed = False
            if "prem" in text.lower():              # only an old AudioAddict address (prem<n>.<domain>) is ever rewritten
                d, changed = self._migrate_legacy_urls(d)
            if changed:
                try:
                    self._write_json(path, d, max_bytes=self._cache_max_bytes, sync=False)
                except (OSError, ValueError):
                    pass
            rows = self._cache_rows(cat, d.get("rows"), local=local)
            # Earlier versions stored category names as station rows, losing every name.
            # Treat those empty files as cache misses so existing profiles recover.
            if cat == "__categories__" and not rows:
                return None
            ts = d.get("ts", 0)
            age = (
                max(0.0, time.time() - float(ts))
                if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts)
                else 0.0
            )
            return rows, age
        except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError, TypeError):
            return None

    def cache_clear_disk(self) -> int:
        n = 0
        for p in self._cache_files():
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
        return n

    def cache_delete(self, cid: str, cat: str) -> None:
        try:
            self._cache_path(cid, cat).unlink()
        except (FileNotFoundError, OSError):
            pass

    def cache_clear_channel(self, cid: str) -> int:
        if not valid_id(cid):
            raise ValueError("Invalid channel identifier")
        n = 0
        for p in self._cache_files(cid=cid):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
        return n

    # ---- data usage + export (for the Cache & Data options tab) ----
    @staticmethod
    def _dir_size(p: Path) -> int:
        total = 0
        stack = [p]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISLNK(st.st_mode):
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            stack.append(Path(entry.path))
                        elif stat.S_ISREG(st.st_mode):
                            total += st.st_size
            except OSError:
                pass
        return total

    def data_usage(self) -> dict:
        """Count the profile in one traversal without following symlinks; safe to call from a worker."""
        cache = icons = other = total = cache_files = 0
        stack: list[tuple[Path, str | None, int]] = [(self.dir, None, 0)]
        while stack:
            current, bucket, depth = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISLNK(st.st_mode):
                            continue
                        entry_bucket = entry.name if depth == 0 else bucket
                        if stat.S_ISDIR(st.st_mode):
                            stack.append((Path(entry.path), entry_bucket, depth + 1))
                        elif stat.S_ISREG(st.st_mode):
                            size = st.st_size
                            total += size
                            if entry_bucket == "cache":
                                cache += size
                                if depth == 1 and entry.name.endswith(".json"):
                                    cache_files += 1
                            elif entry_bucket == "icons":
                                icons += size
                            else:
                                other += size
            except OSError:
                pass
        return {"cache": cache, "icons": icons, "other": other,
                "total": total, "cache_files": cache_files}

    def clear_icons(self) -> int:
        with self._icon_lock:
            self._icon_generation += 1
            n = 0
            for p in self.icon_dir.glob("*"):
                if p.is_file() and p.name != ".nobackup":
                    try:
                        p.unlink()
                        n += 1
                    except OSError:
                        pass
            return n

    @property
    def icon_generation(self) -> int:
        with self._icon_lock:
            return self._icon_generation

    def invalidate_icons(self) -> int:
        """Fence off icon requests already in flight before an asynchronous clear."""
        with self._icon_lock:
            self._icon_generation += 1
            return self._icon_generation

    ICON_MODES = ("off", "full", "small")

    def icon_mode(self) -> str:
        """How per-station icons are cached: 'off' (use each service's own logo for all of its
        stations, no fetching), 'full' (cache the icon as the server sends it), or 'small'
        (downscale to a thumbnail — keeps the art at a fraction of the disk). Migrates the old
        station_favicons bool: missing/True -> 'small', explicit False -> 'off'."""
        m = self.get("station_icon_mode")
        if m in self.ICON_MODES:
            return m
        return "off" if self.get("station_favicons", True) is False else "small"

    def export_bundle(self) -> dict:
        """Everything worth backing up — settings (minus secrets), favourites/history, local
        stations — as one JSON-able dict. Excludes the regenerable cache + icons."""
        from . import __version__

        # Snapshot mutable state under its short-lived lock; never hold it while
        # loading profile files or scrubbing/serializing the export.
        with self._write_lock:
            settings = copy.deepcopy(self.settings)
        secret_values = self._redaction_values(load_keyring=True)
        bookmarks = self.load("bookmarks")
        local = self.load("local")
        return scrub_data({"app": "streamtuner-ng", "version": __version__, "exported": int(time.time()),
                           "settings": settings, "bookmarks": bookmarks,
                           "local": local}, secrets=secret_values)

    def redact(self, text: object) -> str:
        return redact_text(text, self._redaction_values())

    def import_settings(self, settings: object) -> None:
        """Import known, typed preferences; never secrets or ambient network settings."""
        if not isinstance(settings, dict):
            return
        allowed = {
            "theme": str, "app_font_family": str, "app_font_size": int,
            "volume": int, "io_threads": int, "wallpaper_dim": int,
            "audioaddict_quality": str, "station_icon_mode": str, "visualization": str,
            "notifications": bool, "normalize": bool, "show_album_art": bool,
            "show_vu": bool, "wallpaper_enabled": bool, "tray_enabled": bool,
            "tray_close": bool, "tray_icon": str,
        }
        with self._write_lock:
            for key, typ in allowed.items():
                value = settings.get(key)
                if type(value) is typ and (typ is not str or len(value) <= 4096):
                    self.settings[key] = value
        columns = settings.get("visible_columns")
        allowed_columns = {"title", "genre", "bitrate", "format", "listeners", "votes", "country", "description", "playing", "url",
                           "homepage", "listformat", "source"}
        if isinstance(columns, list) and len(columns) <= len(allowed_columns):
            with self._write_lock:
                self.settings["visible_columns"] = [name for name in columns if isinstance(name, str) and name in allowed_columns]
        # Backup imports must not silently enable outbound presence sharing,
        # execute user plugins, select local paths or change stored credentials.
        self.save_settings()

    # ---- typed option access (per-plugin options live here too) ----
    def register_secret(self, key: str) -> None:
        if not valid_id(key):
            raise ValueError("Invalid declared secret key")
        with self._write_lock:
            self._declared_secrets.add(key)
            has_key = key in self.settings
            legacy = self.settings.get(key)
            if has_key and not isinstance(legacy, str):
                self.settings.pop(key, None)
        if isinstance(legacy, str):
            if not self.secrets.contains(key):
                self.secrets.set(key, legacy)
            with self._write_lock:
                self.settings.pop(key, None)
            self.save_settings()

    def get(self, key: str, default: Any = None) -> Any:
        with self._write_lock:
            secret = is_secret_key(key) or key in self._declared_secrets
            value = self.settings.get(key, default)
        if secret:
            return self.secrets.get(key, default)
        if default is not None:
            if (type(default) is int and isinstance(value, bool)) or not isinstance(value, type(default)):
                return default
        if key in ("volume", "io_threads", "wallpaper_dim", "app_font_size"):
            if isinstance(value, bool):
                return default
            limits = {"volume": (0, 100), "io_threads": (1, 32), "wallpaper_dim": (0, 90), "app_font_size": (8, 28)}
            lo, hi = limits[key]
            try:
                return max(lo, min(hi, int(value)))
            except (TypeError, ValueError, OverflowError):
                return default
        return value

    def set(self, key: str, value: Any) -> None:
        with self._write_lock:
            secret = is_secret_key(key) or key in self._declared_secrets
            if not secret:
                self.settings[key] = copy.deepcopy(value)
        if secret:
            self.secrets.set(key, value)
