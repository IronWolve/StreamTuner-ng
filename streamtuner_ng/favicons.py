"""Fetch + cache a streaming service's favicon from its homepage, for the channel
tab icons. Cached on disk (~/.config/streamtuner-ng/icons/) so we don't re-fetch
every launch (DECISIONS D13 — the service's OWN favicon, no third-party service).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import struct
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

from .net import http
from .security import valid_id, valid_url

_LINK = re.compile(r'<link\b[^>]*rel=["\'][^"\']*icon[^"\']*["\'][^>]*>', re.I)
_LINK_TAG = re.compile(r'<link\b[^>]*>', re.I)
_REL_ICON = re.compile(r'rel=["\'][^"\']*icon', re.I)
_APPLE_ICON = re.compile(r'apple-touch-icon', re.I)
_SIZES = re.compile(r'sizes=["\']?(\d+)', re.I)
_HREF = re.compile(r'href=["\']([^"\']+)', re.I)
_STEM_RE = re.compile(r"[a-zA-Z0-9_-]{1,80}\Z")
_CHAN_FILE_RE = re.compile(r"chan_[a-zA-Z0-9_-]{1,80}\.(?:png|ico)\Z")
_ST_FILE_RE = re.compile(r"st_[a-f0-9]{16}\.(?:png|miss)\Z")
_PLS_FILE_RE = re.compile(r"(?im)^\s*File\d+\s*=\s*(\S+)")
_M3U_URL_RE = re.compile(r"(?i)^(https?://\S+)")
_MAGIC = [(b"\x89PNG", "png"), (b"\x00\x00\x01\x00", "ico"), (b"GIF8", "gif"),
          (b"\xff\xd8\xff", "jpg"), (b"BM", "bmp")]
_ALLOWED_FORMATS = frozenset((b"png", b"jpeg", b"jpg", b"gif", b"ico", b"bmp", b"webp"))

_ALLOC_LIMIT_LOCK = threading.Lock()
_ALLOC_LIMIT_SET = False


def _is_svg(data: bytes) -> bool:
    if not data:
        return False
    if data[:2] == b"\x1f\x8b":
        return True
    head = data[:512]
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    stripped = head.lstrip(b" \t\r\n\f\v").lower()
    if stripped.startswith((b"<svg", b"<?xml", b"<!doctype svg")):
        return True
    if stripped.startswith(b"<!--") and b"<svg" in stripped:
        return True
    return False


def _ext(data: bytes) -> str:
    if _is_svg(data):
        return "svg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    for magic, ext in _MAGIC:
        if data.startswith(magic):
            return ext
    return "ico"


_ICON_PX = 64               # cache station/channel icons no larger than this (on-screen box ~16-32px)
_MAX_ICON_BYTES = 16 << 20  # hard download cap (runaway guard): refuse a "favicon" bigger than this
_MAX_ICON_EDGE = 4096
_MAX_ICON_PIXELS = 16_000_000
_ICON_CACHE_BYTES = 128 << 20
_ICON_CACHE_FILES = 4096


def _ensure_allocation_limit(reader_cls) -> None:
    global _ALLOC_LIMIT_SET
    if _ALLOC_LIMIT_SET:
        return
    with _ALLOC_LIMIT_LOCK:
        if _ALLOC_LIMIT_SET:
            return
        try:
            current = reader_cls.allocationLimit()
            if current == 0 or current > 64:
                reader_cls.setAllocationLimit(64)
        except Exception:  # noqa: BLE001
            pass
        _ALLOC_LIMIT_SET = True


def _decode_icon(data: bytes, *, small: bool = True) -> bytes | None:
    """Decode bounded raster images and cache only re-encoded PNG pixels."""
    if not data or len(data) > _MAX_ICON_BYTES or _is_svg(data):
        return None
    try:
        from PySide6.QtCore import QBuffer, QIODevice, Qt
        from PySide6.QtGui import QImageReader
        _ensure_allocation_limit(QImageReader)
        buffer = QBuffer()
        buffer.setData(data)
        buffer.open(QIODevice.ReadOnly)
        reader = QImageReader(buffer)
        fmt = bytes(reader.format()).lower()
        if fmt not in _ALLOWED_FORMATS:
            return None
        edge = _ICON_PX if small else 1024
        count = reader.imageCount()
        if fmt == b"ico" and count > 1:
            best_idx = -1
            best_area = -1
            best_size = None
            for idx in range(min(count, 64)):
                if not reader.jumpToImage(idx):
                    break
                sz = reader.size()
                if not sz.isValid():
                    continue
                w, h = sz.width(), sz.height()
                if w <= 0 or h <= 0 or w > _MAX_ICON_EDGE or h > _MAX_ICON_EDGE or w * h > _MAX_ICON_PIXELS:
                    continue
                area = w * h
                if area > best_area:
                    best_area = area
                    best_idx = idx
                    best_size = sz
            if best_idx < 0 or not reader.jumpToImage(best_idx):
                return None
            size = best_size
        else:
            size = reader.size()
        if not size or not size.isValid():
            return None
        w, h = size.width(), size.height()
        if w <= 0 or h <= 0 or w > _MAX_ICON_EDGE or h > _MAX_ICON_EDGE or w * h > _MAX_ICON_PIXELS:
            return None
        if w > edge or h > edge:
            scaled = size.scaled(edge, edge, Qt.KeepAspectRatio)
            scaled.setWidth(max(1, scaled.width()))
            scaled.setHeight(max(1, scaled.height()))
            reader.setScaledSize(scaled)
        image = reader.read()
        if image.isNull():
            return None
        if image.width() > edge or image.height() > edge:
            image = image.scaled(edge, edge, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        output = QBuffer()
        output.open(QIODevice.WriteOnly)
        return bytes(output.data()) if image.save(output, "PNG") else None
    except Exception:
        return None


def _shrink(data: bytes) -> tuple[bytes, str]:
    encoded = _decode_icon(data)
    return (encoded, "png") if encoded else (b"", "")


def _ico_to_png(data: bytes) -> bytes | None:
    return _decode_icon(data)


def _is_generated_name(name: str) -> bool:
    return bool(_CHAN_FILE_RE.match(name) or _ST_FILE_RE.match(name))


def _store_icon(config, stem: str, data: bytes, *, generation: int | None = None) -> str | None:
    if not _STEM_RE.match(stem):
        return None
    generation = config.icon_generation if generation is None else generation
    encoded = _decode_icon(data, small=config.icon_mode() != "full")
    if not encoded:
        return None
    path = config.icon_dir / f"{stem}.png"
    temporary = None
    with config._icon_lock:
        if generation != config._icon_generation:
            return None
        old_size = None
        try:
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                return None
            if stat.S_ISREG(st.st_mode):
                old_size = st.st_size
        except FileNotFoundError:
            pass
        except OSError:
            return None
        try:
            fd, temporary = tempfile.mkstemp(prefix="icon-", dir=config.icon_dir)
            with os.fdopen(fd, "wb") as out:
                out.write(encoded)
            os.replace(temporary, path)
            temporary = None
            _note_icon_write(config, path, len(encoded), old_size)
            return str(path)
        except OSError:
            return None
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass


def _generated_icon_files(config):
    """Return only names this module creates; leave unrelated profile files alone."""
    files = []
    try:
        with os.scandir(config.icon_dir) as it:
            for entry in it:
                if not _is_generated_name(entry.name):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                files.append(Path(entry.path))
    except OSError:
        pass
    return files


def _trim_icon_cache(config, protect=None) -> None:
    """Bound generated icon storage while preserving the item just fetched."""
    sized, total = [], 0
    protect_path = Path(protect) if protect is not None else None
    try:
        with os.scandir(config.icon_dir) as it:
            for entry in it:
                if not _is_generated_name(entry.name):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += st.st_size
                sized.append((st.st_mtime_ns, Path(entry.path), st.st_size))
    except OSError:
        return
    count = len(sized)
    if total > _ICON_CACHE_BYTES or count > _ICON_CACHE_FILES:
        for _modified, path, size in sorted(sized):
            if total <= _ICON_CACHE_BYTES and count <= _ICON_CACHE_FILES:
                break
            if protect_path is not None and path == protect_path:
                continue
            try:
                path.unlink()
                total -= size
                count -= 1
            except OSError:
                continue
    config._icon_cache_stats = (config.icon_dir, config._icon_generation, count, total)


def _note_icon_write(config, path: Path, new_size: int, old_size: int | None) -> None:
    """Track icon cache count/bytes incrementally under config._icon_lock; scan only on overflow or reset."""
    if not _is_generated_name(path.name):
        return
    stats = getattr(config, "_icon_cache_stats", None)
    if stats is None or stats[0] != config.icon_dir or stats[1] != config._icon_generation:
        _trim_icon_cache(config, protect=path)
        return
    _folder, _gen, count, total = stats
    if old_size is None:
        count += 1
        total += new_size
    else:
        total += new_size - old_size
    if count > _ICON_CACHE_FILES or total > _ICON_CACHE_BYTES:
        _trim_icon_cache(config, protect=path)
    else:
        config._icon_cache_stats = (config.icon_dir, config._icon_generation, count, max(0, total))


def _note_icon_removed(config, size: int) -> None:
    stats = getattr(config, "_icon_cache_stats", None)
    if stats is not None and stats[0] == config.icon_dir and stats[1] == config._icon_generation:
        _folder, _gen, count, total = stats
        config._icon_cache_stats = (config.icon_dir, config._icon_generation, max(0, count - 1), max(0, total - size))


def migrate_ico_to_png(config) -> int:
    """One-time-ish: convert any cached .ico icons to .png in place (no re-download), since Qt renders
    ICO unreliably (esp. 24-bit, e.g. SHOUTcast). Idempotent — once converted, none remain, so later
    startups are a cheap no-op. Returns how many were converted."""
    n = 0
    generation = config.icon_generation
    try:
        icos = list(config.icon_dir.glob("*.ico"))
    except Exception:  # noqa: BLE001
        return 0
    for ico in icos:
        try:
            if ico.is_symlink() or ico.stat().st_size > _MAX_ICON_BYTES:
                continue
            png = _ico_to_png(ico.read_bytes())
            if png:
                with config._icon_lock:
                    if generation != config._icon_generation:
                        break
                    target = ico.with_suffix(".png")
                    if target.is_symlink():
                        continue
                    fd, temporary = tempfile.mkstemp(prefix="icon-migrate-", dir=config.icon_dir)
                    try:
                        with os.fdopen(fd, "wb") as out:
                            out.write(png)
                        os.replace(temporary, target)
                        temporary = None
                        ico.unlink()
                        n += 1
                    finally:
                        if temporary:
                            try:
                                os.unlink(temporary)
                            except OSError:
                                pass
        except Exception:  # noqa: BLE001
            pass
    if n:
        with config._icon_lock:
            if generation == config._icon_generation:
                _trim_icon_cache(config)
    return n


def _usable_cached_icon(path) -> bool:
    try:
        if path.is_symlink() or path.suffix != ".png" or path.stat().st_size > _MAX_ICON_BYTES:
            return False
        with path.open("rb") as stream:
            header = stream.read(24)
        if not header.startswith(b"\x89PNG\r\n\x1a\n"):
            return False
        width, height = struct.unpack(">II", header[16:24])
        return 0 < width <= _MAX_ICON_EDGE and 0 < height <= _MAX_ICON_EDGE and width * height <= _MAX_ICON_PIXELS
    except (OSError, ValueError, struct.error):
        return False


def _recent_miss(path) -> bool:
    try:
        return not path.is_symlink() and path.suffix == ".miss" and time.time() - path.stat().st_mtime < 86400
    except OSError:
        return False


def _cached_station_icon(config, stem: str, generation: int) -> tuple[bool, str | None]:
    """O(1) cache probe for a station icon stem. Returns (recent_miss, usable_png_path)."""
    miss = config.icon_dir / f"{stem}.miss"
    if _recent_miss(miss):
        return True, None
    png = config.icon_dir / f"{stem}.png"
    if _usable_cached_icon(png):
        return False, str(png) if generation == config.icon_generation else None
    return False, None


def _fetch(homepage: str) -> bytes | None:
    """Try the homepage's <link rel=icon>, else fall back to /favicon.ico."""
    if not valid_url(homepage, web=True):
        return None
    href = None
    try:
        html = http.get_text(homepage, timeout=_FAV_TIMEOUT)
        for m in _LINK.finditer(html):
            h = _HREF.search(m.group(0))
            if h:
                candidate = urljoin(homepage, h.group(1).strip())
                if valid_url(candidate, web=True) and not urlparse(candidate).path.lower().endswith((".svg", ".svgz")):
                    href = candidate
                    break
    except Exception:  # noqa: BLE001 — homepage may be unfetchable; fall through
        pass
    if not href:
        p = urlparse(homepage)
        href = f"{p.scheme}://{p.netloc}/favicon.ico"
    try:
        data = http.get_bytes(href, timeout=_FAV_TIMEOUT, max_bytes=_MAX_ICON_BYTES)
        if data and len(data) > 70 and not _is_svg(data):        # skip empty / 1x1 stub / svg responses
            return data
    except Exception:  # noqa: BLE001
        return None
    return None


def ensure_favicon(config, channel) -> str | None:
    """Return a cached favicon path for the channel (fetching once if needed), or None."""
    home = getattr(channel, "homepage", "")
    cid = getattr(channel, "id", "")
    if not valid_url(home, web=True) or not valid_id(cid):
        return None
    generation = config.icon_generation
    existing = config.icon_dir / f"chan_{cid}.png"
    if _usable_cached_icon(existing):
        return str(existing) if generation == config.icon_generation else None
    data = _fetch(home)
    if not data:
        return None
    return _store_icon(config, f"chan_{cid}", data, generation=generation)


_BROWSER_UA = {"User-Agent": http.BROWSER_UA}
_FAV_TIMEOUT = 4   # short per-fetch timeout: favicon network is best-effort, laggy hosts must fail fast


def _hash(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:16]


def _img_size(data: bytes) -> int:
    """Best-effort max(width, height) in px from raw raster image bytes (0 = unknown)."""
    try:
        n = len(data)
        if n >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            return max(w, h)
        if n >= 10 and data[:3] == b"GIF":
            w, h = struct.unpack("<HH", data[6:10])
            return max(w, h)
        if n >= 6 and data[:4] == b"\x00\x00\x01\x00":        # ICO: largest bounded directory entry
            best = 0
            count = min(struct.unpack("<H", data[4:6])[0], 64)
            for i in range(count):
                off = 6 + i * 16
                if off + 16 > n:
                    break
                best = max(best, data[off] or 256, data[off + 1] or 256)
            return best
        if n >= 22 and data[:2] == b"BM":                     # BMP: BITMAPINFOHEADER / BITMAPCOREHEADER
            dib = struct.unpack("<I", data[14:18])[0]
            if dib >= 40 and n >= 26:
                w, h = struct.unpack("<ii", data[18:26])
                return max(abs(w), abs(h)) if w > 0 and h != 0 else 0
            if dib == 12:
                w, h = struct.unpack("<HH", data[18:22])
                return max(w, h)
            return 0
        if n >= 20 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            chunk = data[12:16]
            if chunk == b"VP8X" and n >= 30:
                w = 1 + (data[24] | (data[25] << 8) | (data[26] << 16))
                h = 1 + (data[27] | (data[28] << 8) | (data[29] << 16))
                return max(w, h)
            if chunk == b"VP8L" and n >= 25 and data[20] == 0x2F:
                bits = struct.unpack("<I", data[21:25])[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return max(w, h)
            if chunk == b"VP8 " and n >= 30 and data[23:26] == b"\x9d\x01\x2a":
                w, h = struct.unpack("<HH", data[26:30])
                return max(w & 0x3FFF, h & 0x3FFF)
            return 0
        if n >= 4 and data[:2] == b"\xff\xd8":                # JPEG: scan for a SOF marker
            i = 2
            while i < n:
                if data[i] != 0xFF:
                    return 0
                while i < n and data[i] == 0xFF:              # skip legal 0xFF fill bytes
                    i += 1
                if i >= n:
                    return 0
                mk = data[i]
                i += 1
                if mk in (0xD9, 0xDA):                        # EOI / SOS
                    return 0
                if mk in (0x00, 0x01) or 0xD0 <= mk <= 0xD8:  # standalone markers without length
                    continue
                if i + 2 > n:
                    return 0
                seg_len = struct.unpack(">H", data[i:i + 2])[0]
                if seg_len < 2 or i + seg_len > n:
                    return 0
                if 0xC0 <= mk <= 0xCF and mk not in (0xC4, 0xC8, 0xCC):
                    if seg_len < 7:
                        return 0
                    h, w = struct.unpack(">HH", data[i + 3:i + 7])
                    return max(w, h)
                i += seg_len
            return 0
    except Exception:  # noqa: BLE001
        return 0
    return 0


def _rank_linked_icons(homepage: str, html: str) -> list[str]:
    """Icon URLs declared in the page <link>s, best resolution first: apple-touch-icon
    (~180px) > rel=icon with the largest declared `sizes` > the rest."""
    apple, sized = [], []
    for m in _LINK_TAG.finditer(html):
        tag = m.group(0)
        if not _REL_ICON.search(tag):
            continue
        href = _HREF.search(tag)
        if not href:
            continue
        u = urljoin(homepage, href.group(1).strip())
        if not valid_url(u, web=True):
            continue
        if _APPLE_ICON.search(tag):
            apple.append(u)
        else:
            sm = _SIZES.search(tag)
            sized.append((int(sm.group(1)) if sm else 0, u))
    sized.sort(key=lambda t: t[0], reverse=True)
    return apple + [u for _, u in sized]


def _best_icon_bytes(homepage: str) -> bytes | None:
    """The best-resolution icon for a homepage. Tries the declared icons (apple-touch-icon
    first), then the usual /apple-touch-icon.png and /favicon.ico paths; returns the first that
    decodes to >=96px, else the largest small one found (so we never settle for a 16px stub when
    something bigger exists)."""
    if not valid_url(homepage, web=True):
        return None
    try:
        html = http.get_text(homepage, headers=_BROWSER_UA, timeout=_FAV_TIMEOUT)
    except Exception:  # noqa: BLE001
        html = ""
    cands = _rank_linked_icons(homepage, html)
    p = urlparse(homepage)
    if p.scheme and p.netloc:
        base = f"{p.scheme}://{p.netloc}"
        cands += [f"{base}/apple-touch-icon.png",
                  f"{base}/apple-touch-icon-precomposed.png", f"{base}/favicon.ico"]
    seen: set[str] = set()
    best, best_sz = None, 0
    tries = 0
    for u in cands:
        if u in seen or not valid_url(u, web=True):
            continue
        seen.add(u)
        if tries >= 4:           # cap attempts: a dead/laggy host can't run up a string of timeouts
            break
        tries += 1
        try:
            data = http.get_bytes(u, timeout=_FAV_TIMEOUT, max_bytes=_MAX_ICON_BYTES)
        except Exception:  # noqa: BLE001
            continue
        if not data or len(data) <= 70 or _is_svg(data):
            continue
        sz = _img_size(data)
        if sz >= 96:
            return data
        if sz > best_sz:
            best, best_sz = data, sz
    return best


def favicon_url_for_home(homepage: str) -> str | None:
    """The best icon URL for a homepage: its largest declared <link rel=icon>
    (apple-touch-icon preferred), else /favicon.ico."""
    if not valid_url(homepage, web=True):
        return None
    try:
        html = http.get_text(homepage, headers=_BROWSER_UA, timeout=_FAV_TIMEOUT)
    except Exception:  # noqa: BLE001
        html = ""
    linked = _rank_linked_icons(homepage, html)
    if linked:
        return linked[0]
    p = urlparse(homepage)
    return f"{p.scheme}://{p.netloc}/favicon.ico" if p.scheme and p.netloc else None


def _icy_homepage(url: str) -> str:
    """The station homepage announced in a stream's ICY `icy-url` header (resolving a
    .pls/.m3u playlist to the server first). '' if none."""
    if not valid_url(url, web=True):
        return ""
    server = url
    lower = url.lower()
    if any(x in lower for x in (".pls", ".m3u", "tunein-station")):
        try:
            txt = http.get_text(url, headers=_BROWSER_UA, timeout=_FAV_TIMEOUT)
            m = _PLS_FILE_RE.search(txt)
            if m:
                server = m.group(1).strip()
            else:
                for line in txt.splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    m2 = _M3U_URL_RE.match(stripped)
                    if m2:
                        server = m2.group(1).strip()
                        break
        except Exception:  # noqa: BLE001
            return ""
    if not valid_url(server, web=True):
        return ""
    try:
        with contextlib.closing(
            http.session.get(server, headers={**_BROWSER_UA, "Icy-MetaData": "1"},
                             timeout=_FAV_TIMEOUT, stream=True)
        ) as r:
            home = r.headers.get("icy-url", "") or ""
    except Exception:  # noqa: BLE001
        return ""
    return home if valid_url(home, web=True) else ""


def derive_station_favicon_url(row: dict) -> str | None:
    """For an icon-less station, find a favicon URL via its broadcaster homepage (see
    `_derived_home`: the row `homepage`, else the stream's ICY `icy-url`). Used lazily
    when a station is favourited."""
    home = _derived_home(row)
    return favicon_url_for_home(home) if home else None


def station_favicon(config, url: str, *, _generation: int | None = None) -> str | None:
    """Download + cache a station's favicon (the row's `favicon` URL), keyed by URL
    hash. Returns the cached path, or None. Cached on disk -> no re-fetch next time."""
    if not valid_url(url, web=True):
        return None
    generation = config.icon_generation if _generation is None else _generation
    h = _hash(url)
    missed, cached = _cached_station_icon(config, f"st_{h}", generation)
    if missed:
        return None
    if cached:
        return cached
    try:
        data = http.get_bytes(url, timeout=_FAV_TIMEOUT, max_bytes=_MAX_ICON_BYTES)
        if data and len(data) > 70:
            return _store_icon(config, f"st_{h}", data, generation=generation)
    except Exception:  # noqa: BLE001
        return None
    return None


def _derived_home(row: dict) -> str:
    """The broadcaster homepage for a station: the row `homepage`, else (or for a Live365
    station page, which only yields Live365's own logo) the stream's ICY `icy-url`."""
    home = row.get("homepage", "")
    if not home or "live365.com" in home:
        home = _icy_homepage(row.get("url", ""))
    return home or ""


def derived_station_favicon(config, row: dict, *, _generation: int | None = None) -> str | None:
    """For a station the directory gives no favicon for (Shoutcast, TuneIn, …), derive the
    broadcaster's REAL logo from its own site (row `homepage`, else the stream's ICY `icy-url`),
    preferring a big apple-touch-icon over the tiny /favicon.ico. Cached keyed by the STATION
    url, plus a `.miss` marker for logo-less stations, so the slow round-trip runs once each."""
    surl = row.get("url", "")
    if not valid_url(surl, web=True):
        return None
    generation = config.icon_generation if _generation is None else _generation
    h = _hash("derived:" + surl)
    missed, cached = _cached_station_icon(config, f"st_{h}", generation)
    if missed:
        return None
    if cached:
        return cached
    home = _derived_home(row)
    data = _best_icon_bytes(home) if home else None
    if data:
        return _store_icon(config, f"st_{h}", data, generation=generation)
    marker = config.icon_dir / f"st_{h}.miss"
    temporary = None
    with config._icon_lock:
        if generation != config._icon_generation:
            return None
        old_size = None
        try:
            st = os.lstat(marker)
            if stat.S_ISLNK(st.st_mode):
                return None
            if stat.S_ISREG(st.st_mode):
                old_size = st.st_size
        except FileNotFoundError:
            pass
        except OSError:
            return None
        try:
            fd, temporary = tempfile.mkstemp(prefix="icon-miss-", dir=config.icon_dir)
            os.close(fd)
            os.replace(temporary, marker)   # remember the miss atomically; don't re-derive
            temporary = None
            _note_icon_write(config, marker, 0, old_size)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
    return None


def best_station_icon(config, row: dict, *, refetch: bool = False) -> str | None:
    """The best now-playing art-box icon for a station. Normal: a cached derived (broadcaster)
    icon if present > the directory favicon > derive one. `refetch=True` (Recache) clears every
    cached file for this station and re-fetches, preferring the big derived broadcaster logo."""
    surl = row.get("url", "") or ""
    fav = row.get("favicon", "") or ""
    generation = config.icon_generation
    hd = _hash("derived:" + surl) if surl else ""
    if refetch:
        with config._icon_lock:
            if generation != config._icon_generation:
                return None
            for h in filter(None, (hd, _hash(fav) if fav else "")):
                for suffix in (".png", ".miss", ".ico"):
                    p = config.icon_dir / f"st_{h}{suffix}"
                    try:
                        st = os.lstat(p)
                        if stat.S_ISREG(st.st_mode):
                            p.unlink()
                            _note_icon_removed(config, st.st_size)
                    except OSError:
                        pass
        return derived_station_favicon(config, row, _generation=generation) or (
            station_favicon(config, fav, _generation=generation) if fav else None
        )
    derived_missed = False
    if hd:
        derived_missed, cached = _cached_station_icon(config, f"st_{hd}", generation)
        if cached:
            return cached
    if fav:
        p = station_favicon(config, fav, _generation=generation)
        if p:
            return p
    if hd and not derived_missed:
        return derived_station_favicon(config, row, _generation=generation)
    return None


