"""Embedded libmpv player — internal audio, EQ-ready (DECISIONS D5).

libmpv loads .pls/.m3u/http/ICY streams directly, follows redirects, and exposes
ICY now-playing metadata. We import it lazily and degrade gracefully when libmpv
isn't present (headless WSL, or a box without the lib) — `available` is False and
calls become safe no-ops, so the rest of the app still runs (DECISIONS D9/D5b).
"""

from __future__ import annotations

import ctypes
import math
import re
import threading
import time
from typing import Callable

from ..security import redact_text, valid_url

_LEVEL_KEYS = (
    b"lavfi.astats.1.RMS_level",
    b"lavfi.astats.2.RMS_level",
    b"lavfi.astats.1.Peak_level",
    b"lavfi.astats.2.Peak_level",
    b"lavfi.astats.Overall.RMS_level",
    b"lavfi.astats.Overall.Peak_level",
)
_LEVEL_KEY_SET = frozenset(_LEVEL_KEYS)
_LEVEL_STR_KEYS = tuple(k.decode("ascii") for k in _LEVEL_KEYS)


def _decode_meta(value: object) -> str:
    """Decode raw ICY metadata bytes (UTF-8 -> CP1252 -> Latin-1) so non-UTF-8 titles never render as repr()."""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return raw.decode("cp1252")
            except UnicodeDecodeError:
                return raw.decode("latin-1")
    return ""


def _parse_level(value: object) -> float:
    try:
        num = float(value)
        return num if math.isfinite(num) else -100.0
    except (TypeError, ValueError):
        return -100.0


def _levels_from_map(md: dict, *, bytes_keys: bool = False) -> tuple[float, float, float, float]:
    k1r, k2r, k1p, k2p, kor, kop = _LEVEL_KEYS if bytes_keys else _LEVEL_STR_KEYS
    has1, has2 = k1r in md, k2r in md
    # Missing channel metadata identifies mono; a real stereo channel may
    # simply be silent, and must not be replaced with an Overall average.
    if not has1 and not has2:
        left = right = _parse_level(md.get(kor, -100.0))
        lpk = rpk = _parse_level(md.get(kop, -100.0))
        return (left, right, lpk, rpk)
    left = _parse_level(md.get(k1r, -100.0))
    lpk = _parse_level(md.get(k1p, -100.0))
    if not has2:
        return (left, left, lpk, lpk)
    right = _parse_level(md.get(k2r, -100.0))
    rpk = _parse_level(md.get(k2p, -100.0))
    return (left, right, lpk, rpk)


def clean_icy_title(title: str | bytes) -> str:
    """Some streams (notably iHeart) stuff the ICY title with metadata tags. Two shapes:
      'Police - text="Every Breath You Take" song_spot="M" MediaBaseId="1097153" …'   (old)
      'title="Right Here Waiting",artist="Richard Marx",url="…" song_spot="F" …'        (new)
    Pull out a clean 'Artist - Title'; a normal 'Artist - Title' is returned untouched."""
    if not isinstance(title, str):
        title = _decode_meta(title)
    if not title:
        return ""
    title = title.strip()
    kv = dict(re.findall(r'(\w+)="([^"]*)"', title))   # every key="value" pair in the blob
    # New shape: named title/artist fields (followed by a pile of id="…" junk).
    if kv.get("title") or kv.get("artist"):
        artist, song = (kv.get("artist") or "").strip(), (kv.get("title") or "").strip()
        if artist and song:
            return song if artist.lower() == song.lower() else f"{artist} - {song}"
        return song or artist
    # Old shape: bare 'Artist - text="Song" song_spot="…" …'.
    if 'text="' in title:
        m = re.match(r'^(.*?)\s*-\s*text="([^"]*)"', title)
        if m:
            artist, song = m.group(1).strip(), m.group(2).strip()
            return f"{artist} - {song}" if (artist and song) else (song or artist)
        m2 = re.search(r'text="([^"]*)"', title)
        if m2 and m2.group(1).strip():
            return m2.group(1).strip()
    # Fallback: strip any trailing key="value" advertising junk; else hand it back as-is.
    cleaned = re.sub(r'\s*\b\w+="[^"]*"', '', title).strip(" ,-")
    return cleaned or title


class _InitAborted(Exception):
    """Internal signal used when shutdown arrives while deferred init is in flight."""


class Player:
    def __init__(self, on_nowplaying: Callable[[str], None] | None = None, *, audio_driver: str | None = None,
                 defer_init: bool = False):
        self.available = False
        self.error = ""
        self._audio_driver = audio_driver
        self._mpv = None
        self._mpv_mod = None
        self._dll_handles = []
        self._volume = 70
        self._muted = False
        self._current = ""
        self.PREROLL_GRACE = 10               # extra seconds a pre-roll may take before the sound starts anyway
        self.preroll_secs = 0                 # Options -> Cache & Data -> Stream buffer; 0 starts at once
        self._preroll_gen = 0
        self._pre_paused = False
        self._preroll_lock = threading.RLock()   # the generation check, play, stop, shutdown and unpause share this lock
        self._preroll_base_lock = self._preroll_lock
        self._preroll_cond = threading.Condition(self._preroll_lock)
        self._preroll_wake = threading.Event()
        self._preroll_thread: threading.Thread | None = None
        self._entry_ids: set[int] = set()
        self._adopt_next = False
        self._end_errors: dict[int, str] = {}
        self._event_lock = threading.Lock()
        self._filters: dict[str, str] = {}   # name -> ffmpeg af spec; normalize + EQ share this chain
        self.on_nowplaying = on_nowplaying
        self._init_lock = threading.Lock()
        self._init_done = threading.Event()
        self._shutdown_requested = False
        if not defer_init:
            self.initialize()

    @property
    def initializing(self) -> bool:
        """True while deferred engine initialization has not completed yet."""
        done = getattr(self, "_init_done", None)
        if done is None:
            return False
        return not done.is_set() and not getattr(self, "_shutdown_requested", False)

    def _close_dll_handles(self) -> None:
        for handle in self._dll_handles:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass
        self._dll_handles.clear()

    def initialize(self) -> bool:
        """Load libmpv and create the underlying mpv handle (thread-safe, idempotent)."""
        if self._init_done.is_set():
            return self.available
        with self._init_lock:
            if self._init_done.is_set():
                return self.available
            if self._shutdown_requested:
                self._init_done.set()
                return False
            mpv_obj = None
            try:
                import sys

                # Windows: make sure python-mpv can locate libmpv-2.dll — whether it's bundled in the
                # PyInstaller one-file exe (sys._MEIPASS) or just sitting next to the .exe.
                if sys.platform.startswith("win"):
                    import os
                    path_entries = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
                    seen_paths = {os.path.normcase(p) for p in path_entries}
                    for d in filter(None, (getattr(sys, "_MEIPASS", None),
                                           os.path.dirname(sys.executable))):
                        try:
                            self._dll_handles.append(os.add_dll_directory(d))
                        except (OSError, AttributeError):
                            pass
                        norm_d = os.path.normcase(d)
                        if norm_d not in seen_paths:
                            path_entries.insert(0, d)
                            seen_paths.add(norm_d)
                    os.environ["PATH"] = os.pathsep.join(path_entries)

                if sys.platform == "darwin" and getattr(sys, "frozen", False):
                    import os
                    # ctypes' macOS finder consults this at lookup time. Resolve from
                    # the running bundle, never from Homebrew or the shell cwd.
                    os.environ["DYLD_LIBRARY_PATH"] = sys._MEIPASS

                import mpv  # python-mpv -> libmpv via ctypes
                if self._shutdown_requested:
                    raise _InitAborted()
                if not sys.platform.startswith("win"):
                    import locale
                    try:
                        locale.setlocale(locale.LC_NUMERIC, "C")
                    except locale.Error:
                        pass
                opts = dict(video=False, idle=True, cache=True,
                            config=False, load_unsafe_playlists=False,
                            tls_verify=True,
                            demuxer_max_bytes="16MiB",
                            network_timeout=15)        # dead/stalled streams fail fast — no infinite hang
                if sys.platform.startswith("linux"):
                    import certifi
                    opts["tls_ca_file"] = certifi.where()
                    # prefer PulseAudio on Linux/WSLg: works via pipewire-pulse and dodges the noisy
                    # libpipewire "can't load client.conf" init; falls back to pipewire/alsa if absent.
                    opts["ao"] = "pulse,pipewire,alsa"
                if self._audio_driver is not None:
                    opts["ao"] = self._audio_driver
                # Probe optional script controls and dropout-cushion options on a single
                # uninitialized handle so builds lacking any option degrade cleanly.
                probe = mpv._mpv_create()
                if probe:
                    try:
                        for option in ("load-scripts", "ytdl"):
                            try:
                                mpv._mpv_set_option_string(probe, option.encode(), b"no")
                            except AttributeError as exc:
                                if len(exc.args) < 2 or exc.args[1] != -5:  # MPV_ERROR_OPTION_NOT_FOUND
                                    raise
                            else:
                                opts[option.replace("-", "_")] = False
                        for option, value in (("cache-pause-wait", "3"), ("demuxer-readahead-secs", "10"),
                                              ("cache-secs", "10"), ("audio-buffer", "0.5")):
                            try:
                                mpv._mpv_set_option_string(probe, option.encode(), value.encode())
                            except AttributeError as exc:
                                if len(exc.args) < 2 or exc.args[1] not in (-5, -6, -7):   # not found / bad format / bad value
                                    raise
                            else:
                                opts[option.replace("-", "_")] = float(value) if "." in value else int(value)
                    finally:
                        mpv._mpv_destroy(probe)
                if self._shutdown_requested:
                    raise _InitAborted()
                mpv_obj = mpv.MPV(**opts)

                @mpv_obj.property_observer("metadata")
                def _on_meta(_name, value):   # pragma: no cover (needs audio); runs on mpv's thread
                    try:
                        title = ""
                        if isinstance(value, dict):
                            title = _decode_meta(value.get("icy-title")) or _decode_meta(value.get("title"))
                        title = clean_icy_title(title)
                        cb = self.on_nowplaying
                        if title and cb:
                            cb(title)
                    except Exception:  # noqa: BLE001 — never let a callback crash mpv's event thread
                        pass

                @mpv_obj.event_callback("start-file")
                def _on_start(event):
                    try:
                        data = getattr(event, "data", None)
                        entry_id = getattr(data, "playlist_entry_id", None)
                        if entry_id is None:
                            return
                        with self._event_lock:
                            if self._adopt_next:
                                self._entry_ids.add(entry_id)
                                self._adopt_next = False
                    except Exception:  # noqa: BLE001
                        pass

                @mpv_obj.event_callback("end-file")
                def _on_end(event):
                    try:
                        data = getattr(event, "data", None)
                        if data is None:
                            return
                        reason = getattr(data, "reason", None)
                        entry_id = getattr(data, "playlist_entry_id", None)
                        if reason == 5:  # MPV_END_FILE_REASON_REDIRECT (playlist expansion)
                            insert_id = getattr(data, "playlist_insert_id", 0) or 0
                            insert_num = getattr(data, "playlist_insert_num_entries", 0) or 0
                            with self._event_lock:
                                if entry_id in self._entry_ids or self._adopt_next:
                                    if entry_id is not None:
                                        self._entry_ids.add(entry_id)
                                    self._adopt_next = False
                                    if insert_id and insert_num > 0:
                                        self._entry_ids.update(range(insert_id, insert_id + min(insert_num, 1024)))
                            return
                        if reason != 4:  # MPV_END_FILE_REASON_ERROR
                            return
                        message = mpv._mpv_error_string(data.error).decode('utf-8', errors='replace')
                        with self._event_lock:
                            if self._adopt_next and entry_id is not None:
                                self._entry_ids.add(entry_id)
                                self._adopt_next = False
                            self._end_errors[entry_id] = message
                            while len(self._end_errors) > 16:
                                self._end_errors.pop(next(iter(self._end_errors)))
                    except Exception:  # noqa: BLE001
                        pass

                with self._preroll_lock:
                    if self._shutdown_requested:
                        raise _InitAborted()
                    mpv_obj.volume = self._volume
                    mpv_obj.mute = self._muted
                    self._mpv_mod = mpv
                    self._mpv = mpv_obj
                    self.available = True
                    if self._filters:
                        self._apply_filters()
                # The window enables metering only while the visualization is visible.
            except _InitAborted:
                if mpv_obj is not None:
                    try:
                        mpv_obj.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                self._close_dll_handles()
                self.available = False
            except Exception as exc:  # noqa: BLE001 — any failure -> graceful degrade
                self.error = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                with self._preroll_lock:
                    self.available = False
                    stale = self._mpv or mpv_obj
                    self._mpv = None
                if stale is not None:
                    try:
                        stale.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                self._close_dll_handles()
            finally:
                self._init_done.set()
            return self.available

    def _notify_preroll_locked(self) -> None:
        self._preroll_wake.set()
        if self._preroll_lock is self._preroll_base_lock:
            self._preroll_cond.notify_all()

    # ---- transport (all safe no-ops when unavailable) ----
    def play(self, url: str, *, local: bool = False) -> bool:
        if not valid_url(url, local=local):
            self.error = "Unsupported or invalid network stream URL"
            return False
        init_done = getattr(self, "_init_done", None)
        if init_done is not None and not init_done.is_set() and not getattr(self, "_shutdown_requested", False):
            self.initialize()
        if not self.available:
            return False
        try:
            self.error = ""
            with self._preroll_lock:
                if not self.available or self._mpv is None:
                    return False
                self._preroll_gen += 1
                gen = self._preroll_gen
                self._notify_preroll_locked()
                wait = max(0, min(30, int(self.preroll_secs or 0)))
                self._set_read_ahead(max(10, wait + 5))   # a stream buffer longer than mpv's 10 s cushion must be collectable
                with self._event_lock:
                    self._entry_ids.clear()
                    self._adopt_next = True
                if wait or self._pre_paused:
                    self._mpv.pause = bool(wait)             # hold the sound until the pre-roll is collected
                    self._pre_paused = bool(wait)
                try:
                    res = None
                    if hasattr(self._mpv, "command") and callable(self._mpv.command):
                        res = self._mpv.command("loadfile", url, "replace")
                    else:
                        self._mpv.play(url)
                except Exception:
                    if self._pre_paused:
                        try:
                            self._mpv.pause = False
                        except Exception:  # noqa: BLE001
                            pass
                        self._pre_paused = False
                    with self._event_lock:
                        self._adopt_next = False
                    raise
                self._current = url
                entry_id = res.get("playlist_entry_id") if isinstance(res, dict) else None
                if entry_id is not None:
                    with self._event_lock:
                        self._entry_ids.add(entry_id)
                        self._adopt_next = False
                else:
                    ids = {entry['id'] for entry in (self._mpv.playlist or [])
                           if isinstance(entry, dict) and 'id' in entry}
                    if ids:
                        with self._event_lock:
                            self._entry_ids.update(ids)
                            self._adopt_next = False
                if wait:
                    wake = threading.Event()
                    self._preroll_wake = wake
                    thread = threading.Thread(target=self._release_after, args=(gen, wait, wake), daemon=True,
                                              name="stream-preroll")
                    self._preroll_thread = thread
                    thread.start()
            return True
        except Exception as exc:  # noqa: BLE001
            self.error = redact_text(exc)
            return False

    def _set_read_ahead(self, seconds: int) -> None:
        """How far ahead the player reads and caches. Its own 10 s cushion could never hold a longer stream buffer,
        so a 30 s setting would wait out the whole deadline; a build without one of the options goes without."""
        for name in ("demuxer_readahead_secs", "cache_secs"):
            try:
                setattr(self._mpv, name, seconds)
            except Exception:  # noqa: BLE001
                pass

    def _release_after(self, gen: int, wait: int, wake: threading.Event | None = None) -> None:
        """Start the sound once ``wait`` seconds of the station are collected (never longer than wait + 10 s)."""
        deadline = time.monotonic() + wait + self.PREROLL_GRACE
        saw_active = False
        while True:
            sleep_for = 0.0
            with self._preroll_lock:
                if gen != self._preroll_gen or self._mpv is None:
                    return
                try:
                    if float(self._mpv.demuxer_cache_duration or 0) >= wait:
                        break
                except Exception:  # noqa: BLE001 — property not there yet while the stream opens
                    pass
                try:
                    idle = self._mpv.idle_active
                    if idle is False:
                        saw_active = True
                    elif idle is True and saw_active:
                        break
                except Exception:  # noqa: BLE001
                    pass
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                step = min(0.25, remaining)
                if self._preroll_lock is self._preroll_base_lock:
                    self._preroll_cond.wait(step)
                    continue
                sleep_for = step
            if wake is not None:
                wake.wait(sleep_for)
            else:
                time.sleep(sleep_for)
        with self._preroll_lock:                  # a station started meanwhile must not be unpaused by this old one
            if gen == self._preroll_gen and self._mpv is not None:
                try:
                    self._mpv.pause = False
                except Exception:  # noqa: BLE001
                    pass
                self._pre_paused = False

    @property
    def playback_error(self) -> str:
        """Failure for the current playlist only; old requests cannot poison a new play."""
        if not self.available or self._mpv is None:
            return self.error
        with self._event_lock:
            fallback = set(self._entry_ids)
        try:
            identities = {entry['id'] for entry in (self._mpv.playlist or [])
                          if isinstance(entry, dict) and 'id' in entry
                          and (entry.get('current') or entry.get('playing'))} or fallback
        except Exception:
            identities = fallback
        with self._event_lock:
            return next((self._end_errors[key] for key in sorted(identities, reverse=True)
                         if key in self._end_errors), self.error)

    def stop(self) -> None:
        with self._preroll_lock:
            self._current = ""
            self.error = ""
            self._preroll_gen += 1                # a pre-roll still collecting must not start the sound later
            self._notify_preroll_locked()
            with self._event_lock:
                self._entry_ids.clear()
                self._adopt_next = False
            if self.available and self._mpv is not None:
                try:
                    self._mpv.stop()
                    if self._pre_paused:
                        self._mpv.pause = False
                        self._pre_paused = False
                except Exception:  # noqa: BLE001
                    pass

    # ---- audio filter chain (normalize / EQ / the VU meter all share it) ----
    def _apply_filters(self) -> None:
        if not (self.available and self._mpv is not None):
            return
        # the meter (astats) goes LAST so it measures the FINAL output (after normalize / EQ)
        parts = [v for k, v in self._filters.items() if k != "meter" and v]
        if self._filters.get("meter"):
            parts.append(self._filters["meter"])
        try:
            self._mpv.af = ",".join(parts)
        except Exception:  # noqa: BLE001 — a bad filter must never kill playback
            pass

    def _set_filter(self, name: str, spec: str | None) -> None:
        """Add/replace (spec) or remove (None) a named entry in the audio-filter chain, then push it
        to mpv. Named so normalize, the EQ and the VU meter compose without stepping on each other."""
        lock = getattr(self, "_preroll_lock", None)
        if lock is not None:
            with lock:
                if spec:
                    self._filters[name] = spec
                else:
                    self._filters.pop(name, None)
                self._apply_filters()
            return
        if spec:
            self._filters[name] = spec
        else:
            self._filters.pop(name, None)
        self._apply_filters()

    def enable_meter(self, on: bool = True) -> None:
        """Insert/remove the labelled astats filter that feeds the VU meter — per-frame RMS + peak,
        no look-ahead so it adds zero latency (unlike a normalizer)."""
        self._set_filter("meter", "@vumeter:astats=metadata=1:reset=1" if on else None)

    @staticmethod
    def _read_levels_node(mpv_mod, handle) -> tuple[float, float, float, float] | None:
        MpvNode = mpv_mod.MpvNode
        MpvFormat = mpv_mod.MpvFormat
        out = ctypes.create_string_buffer(ctypes.sizeof(MpvNode))
        try:
            mpv_mod._mpv_get_property(handle, b"af-metadata/vumeter", MpvFormat.NODE, out)
        except Exception:  # noqa: BLE001
            return None
        try:
            node = ctypes.cast(out, ctypes.POINTER(MpvNode)).contents
            node_fmt = node.format.value if hasattr(node.format, "value") else int(node.format)
            if node_fmt != MpvFormat.NODE_MAP or not node.val.map:
                return None
            nmap = node.val.map.contents
            num = nmap.num
            if num < 0:
                return None
            if num == 0:
                return (-100.0, -100.0, -100.0, -100.0)
            if not nmap.keys or not nmap.values:
                return None
            found: dict[bytes, float] = {}
            for i in range(num):
                key = nmap.keys[i]
                if not key or key not in _LEVEL_KEY_SET:
                    continue
                val_node = nmap.values[i]
                fmt = val_node.format.value if hasattr(val_node.format, "value") else int(val_node.format)
                if fmt == MpvFormat.STRING:
                    raw = val_node.val.string
                    found[key] = _parse_level(raw) if raw is not None else -100.0
                elif fmt == MpvFormat.DOUBLE:
                    found[key] = _parse_level(val_node.val.double)
                elif fmt == MpvFormat.INT64:
                    found[key] = _parse_level(val_node.val.int64)
                else:
                    found[key] = -100.0
                if len(found) == len(_LEVEL_KEYS):
                    break
            return _levels_from_map(found, bytes_keys=True)
        finally:
            mpv_mod._mpv_free_node_contents(out)

    def _audio_levels_unlocked(self):
        if not (self.available and self._mpv is not None):
            return None
        mpv_mod = getattr(self, "_mpv_mod", None)
        handle = getattr(self._mpv, "handle", None)
        if (mpv_mod is not None and isinstance(handle, ctypes.c_void_p) and handle.value
                and hasattr(mpv_mod, "_mpv_get_property")
                and hasattr(mpv_mod, "_mpv_free_node_contents")
                and hasattr(mpv_mod, "MpvNode") and hasattr(mpv_mod, "MpvFormat")):
            return self._read_levels_node(mpv_mod, handle)
        try:
            md = self._mpv._get_property("af-metadata/vumeter")
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(md, dict):
            return None
        return _levels_from_map(md, bytes_keys=False)

    def audio_levels(self):
        """(left_dB, right_dB, left_peak_dB, right_peak_dB) from the meter filter, or None."""
        lock = getattr(self, "_preroll_lock", None)
        if lock is not None:
            with lock:
                return self._audio_levels_unlocked()
        return self._audio_levels_unlocked()

    def set_normalize(self, on: bool) -> None:
        """Toggle real-time loudness normalization (ffmpeg `dynaudnorm`) — evens volume across and
        within stations so you stop riding the slider. Tuned for LOW LATENCY: dynaudnorm is a
        look-ahead filter and a big gauss window (g) makes it buffer SECONDS before it outputs, so
        a live station starts late. Small frame (f) + small gauss (g) keeps the delay to a fraction
        of a second; a higher maxgain (m) makes the levelling more audible on quiet stations."""
        self._set_filter("normalize", "dynaudnorm=f=150:g=5:p=0.9:m=12" if on else None)

    @property
    def volume(self) -> int:
        return self._volume

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, on: bool) -> None:
        """Silence the sound without touching the volume, so un-muting returns to the same level."""
        lock = getattr(self, "_preroll_lock", None)
        if lock is not None:
            with lock:
                self._muted = bool(on)
                if self.available and self._mpv is not None:
                    try:
                        self._mpv.mute = self._muted
                    except Exception:  # noqa: BLE001
                        pass
            return
        self._muted = bool(on)
        if self.available and self._mpv is not None:
            try:
                self._mpv.mute = self._muted
            except Exception:  # noqa: BLE001
                pass

    def set_volume(self, v: int) -> None:
        val = max(0, min(100, int(v)))
        lock = getattr(self, "_preroll_lock", None)
        if lock is not None:
            with lock:
                self._volume = val
                if self.available and self._mpv is not None:
                    try:
                        self._mpv.volume = self._volume
                    except Exception:  # noqa: BLE001
                        pass
            return
        self._volume = val
        if self.available and self._mpv is not None:
            try:
                self._mpv.volume = self._volume
            except Exception:  # noqa: BLE001
                pass

    @property
    def is_playing(self) -> bool:
        if not (self.available and self._current):
            return False
        try:                                        # reflect mpv's real state: a dead/ended stream
            return not bool(self._mpv.idle_active)  # goes idle -> is_playing False (no false "playing")
        except Exception:  # noqa: BLE001
            return bool(self._current)

    def buffer_percent(self) -> int | None:
        """libmpv cache fill (0–100) while buffering; None/100 once steady."""
        if not self.available or self._mpv is None:
            return None
        try:
            return self._mpv.cache_buffering_state
        except Exception:  # noqa: BLE001
            return None

    def audio_format(self) -> tuple[int, str]:
        """The playing stream's ACTUAL (bitrate_kbps, codec) once decoding starts — (0, '') if
        unknown. Lets us show bitrate/codec for sources whose directory doesn't advertise it
        (e.g. Live365's sitemap rows)."""
        if not self.available or self._mpv is None:
            return 0, ""
        try:
            br = self._mpv.audio_bitrate
            codec = self._mpv.audio_codec_name or ""
        except Exception:  # noqa: BLE001
            return 0, ""
        return (int(round(br / 1000)) if br else 0), codec

    def now_playing(self) -> str:
        """The live ICY track title from the stream ('' if none). Polled by the UI
        each second — more reliable than the metadata change-observer for song changes."""
        if not self.available or self._mpv is None:
            return ""
        try:
            md = self._mpv.metadata
            if isinstance(md, dict):
                raw = _decode_meta(md.get("icy-title")) or _decode_meta(md.get("title"))
                return clean_icy_title(raw)
        except Exception:  # noqa: BLE001
            pass
        return ""

    def shutdown(self) -> None:
        self._shutdown_requested = True
        init_lock = getattr(self, "_init_lock", None)
        init_done = getattr(self, "_init_done", None)
        if init_lock is not None:
            with init_lock:
                if init_done is not None:
                    init_done.set()
        elif init_done is not None:
            init_done.set()
        with self._preroll_lock:
            self.available = False
            self._current = ""
            self._preroll_gen += 1
            self._pre_paused = False
            self.on_nowplaying = None
            mpv_obj, self._mpv = self._mpv, None
            preroll_thread, self._preroll_thread = self._preroll_thread, None
            self._notify_preroll_locked()
        with self._event_lock:
            self._entry_ids.clear()
            self._adopt_next = False
        if preroll_thread is not None and preroll_thread is not threading.current_thread():
            preroll_thread.join(timeout=1.0)
        try:
            if mpv_obj is not None:
                try:
                    mpv_obj.terminate()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self._close_dll_handles()
