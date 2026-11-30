"""A scrolling spectrum visualizer for the player bar — an alternative to the VU meter.

Driven by the live audio levels (the same astats RMS/peak the VU reads): louder → brighter,
transients flash the highs, silence scrolls to black. The embedded mpv engine doesn't expose
raw FFT bins, so the per-frequency detail is *modelled* from loudness + crest factor rather
than a true transform — a music visualizer, honest about what it is.

Resizable: drag the LEFT edge to stretch it wider (as far as there's room); it snaps back to
its normal width past the minimum, or whenever the window is resized.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QWidget

_BINS = 40
_HISTORY = 256


def _colormap() -> list[int]:
    """256-entry LUT: black → blue → green → yellow → red (classic spectrogram heat)."""
    stops = [(0.0, (0, 0, 0)), (0.22, (24, 28, 120)), (0.5, (24, 160, 96)),
             (0.76, (232, 200, 48)), (1.0, (236, 60, 45))]
    lut: list[int] = []
    for i in range(256):
        t = i / 255.0
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t0 <= t <= t1:
                f = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
                r = int(c0[0] + (c1[0] - c0[0]) * f)
                g = int(c0[1] + (c1[1] - c0[1]) * f)
                b = int(c0[2] + (c1[2] - c0[2]) * f)
                lut.append(0xFF000000 | (r << 16) | (g << 8) | b)
                break
    return lut


_LUT: tuple[int, ...] = tuple(_colormap())
_BASE_W: tuple[float, ...] = tuple((1.0 - i / (_BINS - 1)) ** 1.4 for i in range(_BINS))
_CREST_W: tuple[float, ...] = tuple((i / (_BINS - 1)) ** 0.8 for i in range(_BINS))


class Spectrogram(QWidget):
    BINS = _BINS              # vertical frequency bins
    HISTORY = _HISTORY        # columns kept (the time axis)
    DEFAULT_W = 150           # normal width; drag the left edge to grow
    _HANDLE = 6               # px near the left edge that begins a resize drag
    _FLOOR_DB = -48.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lut = _LUT
        self._img = QImage(self.HISTORY, self.BINS, QImage.Format_RGB32)
        self._img.fill(0)
        # Ring-buffer write cursor (oldest slot, overwritten next). Starting at HISTORY - 1 means
        # the first push writes to column HISTORY - 1 and advances _head to 0 (no split needed).
        self._head = self.HISTORY - 1
        self._idle_columns = self.HISTORY
        self._t = 0
        self._dragging = False
        self._drag_right = 0
        self.setFixedWidth(self.DEFAULT_W)
        self.setMinimumHeight(22)
        self.setMouseTracking(True)
        self.setToolTip("Level history — drag the left edge to widen it")

    # ---- data feed (called ~30 fps by the main window) ----
    def push(self, rms_db: float, crest_db: float) -> None:
        """Add one column from the live level: rms_db ≈ loudness, crest_db = peak − rms."""
        rms = self._norm(rms_db)
        if rms == 0.0:
            self.idle()
            return
        self._idle_columns = 0
        crest = 0.0 if not math.isfinite(crest_db) else max(0.0, min(1.0, crest_db / 24.0))
        self._t += 1
        x = self._head
        self._head = (x + 1) % self.HISTORY
        img = self._img
        lut = _LUT
        t_phase = self._t * 0.3
        bins_last = self.BINS - 1
        cr_rms = crest * rms
        shimmer_amp = 0.12 * rms
        for i in range(self.BINS):
            base = rms * _BASE_W[i] + cr_rms * _CREST_W[i]
            shimmer = shimmer_amp * (0.5 + 0.5 * math.sin(t_phase + i * 0.7))
            v = base + shimmer
            if v > 1.0:
                v = 1.0
            elif v < 0.0:
                v = 0.0
            img.setPixel(x, bins_last - i, lut[int(v * 255)])   # low freq at bottom
        self.update()

    def idle(self) -> None:
        """No audio: scroll in a black column so it fades out."""
        if self._idle_columns >= self.HISTORY:
            return
        self._idle_columns += 1
        self._t += 1
        x = self._head
        self._head = (x + 1) % self.HISTORY
        img = self._img
        for y in range(self.BINS):
            img.setPixel(x, y, 0)
        self.update()

    def _norm(self, db: float) -> float:
        if db != db or db <= self._FLOOR_DB:   # NaN (bad astats value) or below the floor -> silence
            return 0.0
        return max(0.0, min(1.0, (db - self._FLOOR_DB) / (-self._FLOOR_DB)))

    def reset(self) -> None:
        """Clear old history without keeping a stopped visualization timer alive."""
        if self._idle_columns < self.HISTORY:
            self._img.fill(0)
            self._head = self.HISTORY - 1
            self._idle_columns = self.HISTORY
            self._t = 0
            self.update()

    # ---- paint ----
    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        head = self._head
        if head == 0:
            p.drawImage(self.rect(), self._img)
        else:
            rect = self.rect()
            w = float(rect.width())
            h = float(rect.height())
            tail = self.HISTORY - head
            split_x = w * tail / self.HISTORY
            p.drawImage(
                QRectF(0.0, 0.0, split_x, h),
                self._img,
                QRectF(float(head), 0.0, float(tail), float(self.BINS)),
            )
            p.drawImage(
                QRectF(split_x, 0.0, w - split_x, h),
                self._img,
                QRectF(0.0, 0.0, float(head), float(self.BINS)),
            )
        p.end()

    # ---- left-edge resize ----
    def reset_width(self) -> None:
        if self.width() != self.DEFAULT_W:
            self.setFixedWidth(self.DEFAULT_W)

    def _max_width(self) -> int:
        win = self.window().width() if self.window() else 800
        return max(self.DEFAULT_W, min(int(win * 0.45), 640))

    def mouseMoveEvent(self, e) -> None:
        if self._dragging:
            if not (e.buttons() & Qt.LeftButton):
                self._dragging = False
                return
            self.setFixedWidth(max(self.DEFAULT_W,
                                   min(self._drag_right - e.globalPosition().toPoint().x(), self._max_width())))
        else:
            self.setCursor(Qt.SizeHorCursor if e.position().x() <= self._HANDLE else Qt.ArrowCursor)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton and e.position().x() <= self._HANDLE:
            self._dragging = True
            self._drag_right = self.mapToGlobal(self.rect().topRight()).x() + 1

    def mouseReleaseEvent(self, _e) -> None:
        self._dragging = False
