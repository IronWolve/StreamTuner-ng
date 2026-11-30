"""Wallpaper support: a background widget that paints an image behind the central content, plus a
generated "synthwave" background (sunset + neon perspective grid) so the Synthwave theme ships one
without bundling a binary asset.

The widget paints the image cover-scaled with a configurable dim overlay; the theme stylesheet makes
the panels translucent (see theme.stylesheet(translucent=True)) so the wallpaper shows through behind
the station list. With no wallpaper set it paints nothing — the normal theme background shows, so
non-wallpaper themes are completely unaffected.
"""

from __future__ import annotations

import os
import stat
import time
from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QPointF, QSize, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QImage,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

_BUILTIN_CACHE: dict[str, QPixmap | None] = {}   # spec -> QPixmap: generate Synthwave / decode bundled JPEGs once
_CUSTOM_CACHE: OrderedDict[tuple[str, int, int], QPixmap] = OrderedDict()
_CUSTOM_CACHE_LIMIT = 2
MAX_SIDE = 2560                 # longest side kept for a user's picture: more only slows every resize
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_DIM = 16384
MAX_PIXELS = 64_000_000
_ALLOWED_FORMATS = frozenset((b"png", b"jpeg", b"jpg", b"webp", b"bmp", b"gif"))

# Bundled wallpaper images (in streamtuner_ng/assets/wallpapers/), keyed by their short spec name.
_BUNDLED = {
    "vaporwave-1": "wallpapers/vaporwave-1.jpg",
    "vaporwave-2": "wallpapers/vaporwave-2.jpg",
}
# The selectable wallpaper list shown in Options → Themes (spec, label). '' = the active theme's own.
BUILTIN_WALLPAPERS = [
    ("", "Theme default"),
    ("synthwave", "Synthwave (neon grid)"),
    ("vaporwave-1", "Vaporwave 1"),
    ("vaporwave-2", "Vaporwave 2"),
]


def clear_caches() -> None:
    """Release module-level QPixmap caches before QApplication teardown."""
    _BUILTIN_CACHE.clear()
    _CUSTOM_CACHE.clear()


class WallpaperWidget(QWidget):
    """A plain container that, when given a pixmap, paints it (cover-scaled, centered) plus a dim
    overlay behind its child widgets. Used as the window's central widget."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("wallpaperBack")
        self._pix: QPixmap | None = None
        self._scaled: QPixmap | None = None      # cover-scaled to (_scaled_size, _scaled_dpr)
        self._scaled_size = None
        self._scaled_dpr = 0.0
        self._dim = 35
        self._last_rescale = 0.0
        self._settle = QTimer(self)               # after a resize stops, the quick scale is redone smoothly
        self._settle.setSingleShot(True)
        self._settle.timeout.connect(self._smooth_now)

    def _smooth_now(self) -> None:
        self._scaled = None
        self.update()

    def set_wallpaper(self, pix: QPixmap | None, dim: int = 35) -> None:
        self._settle.stop()
        pix = pix if (pix is not None and not pix.isNull()) else None
        if pix is not self._pix:
            self._pix = pix
            self._scaled = None                  # source changed -> drop the cached scale
            self._scaled_size = None
            self._scaled_dpr = 0.0
        self._dim = max(0, min(90, int(dim)))
        self.update()

    def set_dim(self, dim: int) -> None:
        """Change only the overlay opacity; keep decoded and size-scaled image caches intact."""
        dim = max(0, min(90, int(dim)))
        if dim == self._dim:
            return
        self._dim = dim
        self.update()

    def has_wallpaper(self) -> bool:
        return self._pix is not None

    def paintEvent(self, e):
        if self._pix is None:
            super().paintEvent(e)               # no wallpaper -> normal (transparent) background
            return
        size = self.size()
        dpr = max(1.0, float(self.devicePixelRatioF()))
        if self._scaled is None or self._scaled_size != size or self._scaled_dpr != dpr:
            # Scale once per (size, dpr) change — cover-fit in physical pixels, then cache it.
            # While the window edge is being dragged the sizes come fast: scale quickly then, and
            # smoothly once it has stopped.
            now = time.monotonic()
            dragging = self._scaled is not None and now - self._last_rescale < 0.15
            target = QSize(max(1, round(size.width() * dpr)), max(1, round(size.height() * dpr)))
            scaled = self._pix.scaled(target, Qt.KeepAspectRatioByExpanding,
                                      Qt.FastTransformation if dragging else Qt.SmoothTransformation)
            scaled.setDevicePixelRatio(dpr)
            self._scaled = scaled
            self._scaled_size = size
            self._scaled_dpr = dpr
            self._last_rescale = now
            if dragging:
                self._settle.start(150)
        scaled = self._scaled
        sdpr = scaled.devicePixelRatio() or 1.0
        p = QPainter(self)
        x = (self.width() - round(scaled.width() / sdpr)) // 2     # center the oversized (cover) pixmap
        y = (self.height() - round(scaled.height() / sdpr)) // 2
        p.drawPixmap(x, y, scaled)
        if self._dim:                                # darken so translucent panels + text stay readable
            p.fillRect(self.rect(), QColor(0, 0, 0, int(self._dim / 90 * 235)))
        p.end()


def synthwave_image(w: int = 1600, h: int = 1000) -> QImage:
    """Thread-safe generated outrun/synthwave background: purple→pink sunset sky, a glowing sun
    on the horizon, a dark ground, and a cyan perspective grid."""
    img = QImage(w, h, QImage.Format_RGB32)
    img.fill(Qt.black)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    horizon = int(h * 0.62)

    sky = QLinearGradient(0, 0, 0, horizon)
    sky.setColorAt(0.0, QColor(13, 11, 30))
    sky.setColorAt(0.55, QColor(95, 10, 135))
    sky.setColorAt(1.0, QColor(255, 42, 109))
    p.fillRect(0, 0, w, horizon, sky)

    cx, r = w / 2, h * 0.26
    sun = QRadialGradient(QPointF(cx, horizon), r)
    sun.setColorAt(0.0, QColor(255, 204, 102))
    sun.setColorAt(0.6, QColor(255, 110, 199))
    sun.setColorAt(1.0, QColor(255, 42, 109, 0))
    p.setPen(Qt.NoPen)
    p.setBrush(sun)
    p.drawEllipse(QPointF(cx, horizon), r, r)

    p.fillRect(0, horizon, w, h - horizon, QColor(5, 3, 10))     # ground

    grid = QPen(QColor(5, 217, 232, 170))
    grid.setWidthF(1.4)
    p.setPen(grid)
    n = 12
    for i in range(-n, n + 1):                                   # vertical lines converging at the horizon
        xb = cx + i * (w / (n * 1.1))
        p.drawLine(QPointF(cx, horizon), QPointF(xb, h))
    rows = 14
    for j in range(1, rows + 1):                                 # horizontal lines, denser toward the horizon
        t = j / rows
        yy = horizon + (h - horizon) * (t * t)
        p.drawLine(QPointF(0, yy), QPointF(w, yy))

    glow = QPen(QColor(255, 42, 109, 200))                       # hot-pink horizon line
    glow.setWidthF(2.5)
    p.setPen(glow)
    p.drawLine(QPointF(0, horizon), QPointF(w, horizon))
    p.end()
    return img


def synthwave_pixmap(w: int = 1600, h: int = 1000) -> QPixmap:
    """UI-thread QPixmap version of the generated synthwave background."""
    return QPixmap.fromImage(synthwave_image(w, h))


def _resolve_wallpaper_path(spec: str, base_dir=None) -> tuple[Path, os.stat_result] | None:
    """Resolve and validate a custom wallpaper path without following symlinks, CWD shadows,
    path traversal outside ``base_dir``, non-regular files, or oversized files."""
    if not isinstance(spec, str) or not spec:
        return None
    raw = Path(spec)
    try:
        if raw.is_absolute():
            candidate = raw
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return None
            if not (0 < st.st_size <= MAX_FILE_BYTES):
                return None
            resolved = candidate.resolve()
            st2 = resolved.stat()
            if not stat.S_ISREG(st2.st_mode) or not (0 < st2.st_size <= MAX_FILE_BYTES):
                return None
            return resolved, st2
        # Relative spec: look ONLY inside base_dir, never the current working directory.
        if base_dir is None:
            return None
        base_resolved = Path(base_dir).resolve()
        candidate = Path(base_dir) / raw
        st = os.lstat(candidate)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        if not (0 < st.st_size <= MAX_FILE_BYTES):
            return None
        resolved = candidate.resolve()
        if not resolved.is_relative_to(base_resolved):
            return None
        st2 = resolved.stat()
        if not stat.S_ISREG(st2.st_mode) or not (0 < st2.st_size <= MAX_FILE_BYTES):
            return None
        return resolved, st2
    except (OSError, RuntimeError, ValueError):
        return None


def _read_bounded_image(path: Path) -> QImage | None:
    """Decode a raster image via QImageReader with header dimension/pixel caps and decode-time scaling."""
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    fmt = bytes(reader.format()).lower()
    if fmt not in _ALLOWED_FORMATS:
        return None
    sz = reader.size()
    w, h = sz.width(), sz.height()
    if not (0 < w <= MAX_DIM and 0 < h <= MAX_DIM and w * h <= MAX_PIXELS):
        return None
    if max(w, h) > MAX_SIDE:
        scaled = sz.scaled(MAX_SIDE, MAX_SIDE, Qt.KeepAspectRatio)
        scaled.setWidth(max(1, scaled.width()))
        scaled.setHeight(max(1, scaled.height()))
        reader.setScaledSize(scaled)
    img = reader.read()
    if img.isNull():
        return None
    if max(img.width(), img.height()) > MAX_SIDE:
        img = img.scaled(MAX_SIDE, MAX_SIDE, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    return img


def load_wallpaper_image(spec: str, base_dir=None) -> QImage | None:
    """Thread-safe wallpaper loader returning a bounded QImage (safe to call on background I/O threads)."""
    if not spec:
        return None
    if spec == "synthwave":
        return synthwave_image()
    if spec in _BUNDLED:
        from .. import asset_path
        return _read_bounded_image(Path(asset_path(_BUNDLED[spec])))
    found = _resolve_wallpaper_path(spec, base_dir)
    if found is None:
        return None
    resolved, _st = found
    return _read_bounded_image(resolved)


def wallpaper_from_image(spec: str, image: QImage | None, base_dir=None) -> QPixmap | None:
    """UI-thread helper: convert an off-thread QImage to a QPixmap and admit it to the wallpaper caches."""
    if not spec or image is None or image.isNull():
        return None
    pm = QPixmap.fromImage(image)
    if pm.isNull():
        return None
    if spec == "synthwave" or spec in _BUNDLED:
        _BUILTIN_CACHE[spec] = pm
        return pm
    found = _resolve_wallpaper_path(spec, base_dir)
    if found is not None:
        resolved, st = found
        key = (str(resolved), st.st_mtime_ns, st.st_size)
        _CUSTOM_CACHE[key] = pm
        _CUSTOM_CACHE.move_to_end(key)
        while len(_CUSTOM_CACHE) > _CUSTOM_CACHE_LIMIT:
            _CUSTOM_CACHE.popitem(last=False)
    return pm


def load_wallpaper(spec: str, base_dir=None) -> QPixmap | None:
    """Resolve a wallpaper spec to a pixmap: 'synthwave' -> the generated image; a bundled name
    (BUILTIN_WALLPAPERS, e.g. 'vaporwave-1') -> the shipped asset; an absolute file path, or a bare
    filename found in `base_dir` (the themes folder, so a shared theme can ship its own image) ->
    that image; anything else -> None."""
    if not spec:
        return None
    if spec in _BUILTIN_CACHE:                       # already generated/decoded -> reuse (no rework)
        return _BUILTIN_CACHE[spec]
    if spec == "synthwave":
        pm = synthwave_pixmap()
        _BUILTIN_CACHE[spec] = pm
        return pm
    if spec in _BUNDLED:                              # a bundled image (Vaporwave 1/2)
        from .. import asset_path
        img = _read_bounded_image(Path(asset_path(_BUNDLED[spec])))
        pm = QPixmap.fromImage(img) if img is not None else None
        pm = pm if (pm is not None and not pm.isNull()) else None
        _BUILTIN_CACHE[spec] = pm
        return pm
    found = _resolve_wallpaper_path(spec, base_dir)
    if found is None:
        return None
    resolved, st = found
    key = (str(resolved), st.st_mtime_ns, st.st_size)
    if key in _CUSTOM_CACHE:
        _CUSTOM_CACHE.move_to_end(key)
        return _CUSTOM_CACHE[key]
    img = _read_bounded_image(resolved)
    if img is None:
        return None
    pm = QPixmap.fromImage(img)
    if pm.isNull():
        return None
    _CUSTOM_CACHE[key] = pm
    _CUSTOM_CACHE.move_to_end(key)
    while len(_CUSTOM_CACHE) > _CUSTOM_CACHE_LIMIT:
        _CUSTOM_CACHE.popitem(last=False)
    return pm
