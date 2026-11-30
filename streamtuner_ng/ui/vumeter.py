"""A small stereo VU / level meter for the player bar: two horizontal bars (L on top, R below)
that bounce with the live audio level, green → amber → red, each with a peak-hold tick. Fed from
mpv's `astats` audio filter (per-frame RMS + peak), polled by the main window ~30×/s."""

from __future__ import annotations

from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter
from PySide6.QtWidgets import QWidget

_FLOOR_DB = -48.0          # bottom of the scale (silence); 0 dB = full bar
_TRACK_COLOR = QColor(22, 24, 27)
_PEAK_COLOR = QColor(240, 240, 240)
_GRAD_GREEN = QColor(80, 230, 150)
_GRAD_AMBER = QColor(225, 205, 90)
_GRAD_RED = QColor(230, 90, 60)


def _norm(db: float) -> float:
    """Map a dB level (≤0) onto 0..1 across the meter's floor..0 dB range."""
    if db != db:           # NaN guard
        return 0.0
    return max(0.0, min(1.0, (db - _FLOOR_DB) / -_FLOOR_DB))


class VuMeter(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("vuMeter")
        self.setFixedSize(150, 24)
        self.setToolTip("Audio level  (L / R)")
        self._l = self._r = 0.0          # smoothed bar levels, 0..1
        self._lpk = self._rpk = 0.0      # peak-hold, 0..1
        self._last_key = (0, 0, -1, -1)
        self._grad_w = -1
        self._grad_brush: QBrush | None = None

    # smoothing per update (~30 fps): ease UP moderately, fall SLOWLY. This low-passes the jittery
    # per-frame RMS so the bars glide like a real VU needle instead of flickering.
    _ATTACK = 0.25
    _DECAY = 0.08

    def _ease(self, cur: float, target: float) -> float:
        return cur + (target - cur) * (self._ATTACK if target > cur else self._DECAY)

    def _paint_key(self) -> tuple[int, int, int, int]:
        w = self.width()
        fw_l = round(w * self._l)
        fw_r = round(w * self._r)
        px_l = min(w - 2, round(w * self._lpk)) if self._lpk > 0.01 else -1
        px_r = min(w - 2, round(w * self._rpk)) if self._rpk > 0.01 else -1
        return (fw_l, fw_r, px_l, px_r)

    def _update_if_changed(self) -> None:
        key = self._paint_key()
        if key != self._last_key:
            self._last_key = key
            self.update()

    def set_db(self, l_db: float, r_db: float, lpk_db: float, rpk_db: float) -> None:
        tl = _norm(l_db)
        tr = _norm(r_db)
        self._l = self._ease(self._l, tl)
        self._r = self._ease(self._r, tr)
        if tl == 0.0 and self._l < 0.004:
            self._l = 0.0
        if tr == 0.0 and self._r < 0.004:
            self._r = 0.0
        tlpk = _norm(lpk_db)
        trpk = _norm(rpk_db)
        self._lpk = max(tlpk, self._lpk - 0.015)   # peak tick hangs, then drifts down
        self._rpk = max(trpk, self._rpk - 0.015)
        if tlpk == 0.0 and self._lpk < 0.004:
            self._lpk = 0.0
        if trpk == 0.0 and self._rpk < 0.004:
            self._rpk = 0.0
        self._update_if_changed()

    def idle(self) -> None:
        """Called when nothing's playing — decay smoothly to rest, then stop repainting."""
        if max(self._l, self._r, self._lpk, self._rpk) < 0.004:
            if self._l or self._r or self._lpk or self._rpk:
                self._l = self._r = self._lpk = self._rpk = 0.0
                self._update_if_changed()
            return
        self._l *= 0.75
        self._r *= 0.75
        self._lpk = max(0.0, self._lpk - 0.03)
        self._rpk = max(0.0, self._rpk - 0.03)
        self._update_if_changed()

    def reset(self) -> None:
        """Clear held levels when the window suspends visualization polling."""
        if self._l or self._r or self._lpk or self._rpk:
            self._l = self._r = self._lpk = self._rpk = 0.0
            self._update_if_changed()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        w, h = self.width(), self.height()
        gap = 4
        bh = (h - gap) // 2
        if self._grad_w != w or self._grad_brush is None:
            grad = QLinearGradient(0, 0, w, 0)
            grad.setColorAt(0.0, _GRAD_GREEN)    # green
            grad.setColorAt(0.65, _GRAD_AMBER)   # amber
            grad.setColorAt(0.88, _GRAD_RED)     # red
            self._grad_brush = QBrush(grad)
            self._grad_w = w
        brush = self._grad_brush
        for i, (lvl, pk) in enumerate(((self._l, self._lpk), (self._r, self._rpk))):
            y = i * (bh + gap)
            p.fillRect(0, y, w, bh, _TRACK_COLOR)
            fw = round(w * lvl)
            if fw > 0:
                p.fillRect(0, y, fw, bh, brush)          # LogicalMode gradient revealed up to fw
            if pk > 0.01:
                px = min(w - 2, round(w * pk))
                p.fillRect(px, y, 2, bh, _PEAK_COLOR)    # peak-hold tick
        p.end()
