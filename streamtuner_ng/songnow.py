"""Ask a station's stream which song it is announcing right now (the ICY title blocks).

Only streams that announce titles can answer: a direct stream whose server sends `icy-metaint`.
Playlist addresses (.pls, .m3u, .asx, TuneIn) are followed to their first stream; HLS and servers
without title blocks answer with an empty string. Reads at most 400 kB per station.
"""

from __future__ import annotations

import re
import threading
import time
from urllib.parse import urlsplit

from .net import http
from .player.mpv_player import clean_icy_title
from .security import valid_url

MAX_READ = 400 * 1024                 # bytes of stream read at most
MIN_METAINT = 8                       # reject 1-byte intervals that would spin hundreds of thousands of reads
MAX_METAINT = 256 * 1024              # a larger block interval is not a title stream
PLAYLIST_BYTES = 64 * 1024
_SKIP_CHUNK = 8192
_TITLE = re.compile(r"StreamTitle='(.*?)'\s*;|StreamTitle='(.*)'", re.S)
_PLS_RE = re.compile(r"(?im)^\s*File\d+\s*=\s*(\S+)")
_REF_RE = re.compile(r"""(?is)<ref\b[^>]*\bhref\s*=\s*(["'])(.+?)\1""")
_M3U_RE = re.compile(r"(?im)^\s*(https?://\S+)")


def first_stream(text: str) -> str:
    """The first stream address in a .pls / .m3u / .asx playlist text ('' if none)."""
    match = _PLS_RE.search(text)
    if match:
        return match.group(1).strip()
    match = _REF_RE.search(text)
    if match:
        return match.group(2).strip()
    match = _M3U_RE.search(text)
    if match:
        return match.group(1).strip()
    return ""


def parse_title(block: bytes) -> str:
    """'StreamTitle' out of one metadata block (UTF-8, else Latin-1); '' if there is none."""
    try:
        text = block.rstrip(b"\x00").decode("utf-8")
    except UnicodeDecodeError:
        text = block.rstrip(b"\x00").decode("latin-1")
    match = _TITLE.search(text)
    if not match:
        return ""
    return clean_icy_title((match.group(1) if match.group(1) is not None else match.group(2) or "").strip())


def _read_exact(raw, count: int, deadline: float, cancel_event: threading.Event | None = None) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("cancelled")
        if time.monotonic() > deadline:
            raise TimeoutError("stream too slow")
        chunk = raw.read(count - len(buf))
        if not chunk:
            raise EOFError("stream ended")
        buf.extend(chunk)
    return bytes(buf)


def _skip_exact(raw, count: int, deadline: float, cancel_event: threading.Event | None = None) -> None:
    remaining = count
    while remaining > 0:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("cancelled")
        if time.monotonic() > deadline:
            raise TimeoutError("stream too slow")
        chunk = raw.read(min(_SKIP_CHUNK, remaining))
        if not chunk:
            raise EOFError("stream ended")
        remaining -= len(chunk)


def _is_playlist(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith((".pls", ".m3u", ".asx")) or "tunein-station" in url.lower()


def current_song(url: str, timeout: float = 8.0, *, cancel_event: threading.Event | None = None) -> str:
    """The song `url` announces now, or '' (never raises)."""
    try:
        return _current_song(url, timeout, cancel_event)
    except Exception:  # noqa: BLE001 - one dead station must not stop the others
        return ""


def _current_song(url: str, timeout: float, cancel_event: threading.Event | None = None) -> str:
    if cancel_event is not None and cancel_event.is_set():
        return ""
    deadline = time.monotonic() + timeout * 2
    if not valid_url(url, web=True):
        return ""
    if urlsplit(url).path.lower().endswith(".m3u8"):
        return ""                                                   # HLS carries no ICY title blocks
    if _is_playlist(url):
        if cancel_event is not None:
            with http.request_context(deadline, cancel_event):
                text = http.get_text(url, headers={"User-Agent": http.BROWSER_UA},
                                     timeout=timeout, max_bytes=PLAYLIST_BYTES)
        else:
            text = http.get_text(url, headers={"User-Agent": http.BROWSER_UA},
                                 timeout=timeout, max_bytes=PLAYLIST_BYTES)
        if cancel_event is not None and cancel_event.is_set():
            return ""
        url = first_stream(text)
        if not valid_url(url, web=True):
            return ""
        if urlsplit(url).path.lower().endswith(".m3u8"):
            return ""
    if cancel_event is not None and cancel_event.is_set():
        return ""
    headers = {"User-Agent": http.BROWSER_UA, "Icy-MetaData": "1", "Accept-Encoding": "identity"}
    if cancel_event is not None:
        with http.request_context(deadline, cancel_event):
            response = http.session.get(url, headers=headers, timeout=timeout, stream=True)
    else:
        response = http.session.get(url, headers=headers, timeout=timeout, stream=True)
    try:
        raw_interval = (response.headers.get("icy-metaint") or "").strip()
        if response.status_code >= 400 or not raw_interval.isascii() or not raw_interval.isdigit():
            return ""
        step = int(raw_interval)
        if not MIN_METAINT <= step <= MAX_METAINT:
            return ""
        raw, used = response.raw, 0
        while used + step + 1 <= MAX_READ:
            _skip_exact(raw, step, deadline, cancel_event)
            size = _read_exact(raw, 1, deadline, cancel_event)[0] * 16
            used += step + 1 + size
            if size:
                title = parse_title(_read_exact(raw, size, deadline, cancel_event))
                if title:
                    return title
        return ""
    finally:
        response.close()


__all__ = ["current_song", "first_stream", "parse_title"]
