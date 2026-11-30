"""Remember where a window of its own was left: its size and place, per kind of window.

Saved in the ``dialog_bounds`` setting as ``{name: [x, y, width, height]}``; restored only when it
still lands on a connected screen, otherwise the window opens centred over its owner.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer
from PySide6.QtGui import QGuiApplication

SETTING = "dialog_bounds"
MAX_KINDS = 64


def _valid(value) -> QRect | None:
    if not (isinstance(value, (list, tuple)) and len(value) == 4):
        return None
    if any(isinstance(v, bool) or not isinstance(v, int) for v in value):
        return None
    x, y, w, h = value
    if not (120 <= w <= 20000 and 80 <= h <= 20000 and abs(x) < 100000 and abs(y) < 100000):
        return None
    return QRect(x, y, w, h)


def _best_screen(rect: QRect):
    """Return the connected screen with the largest usable overlap with ``rect``, or None."""
    best = None
    best_area = 0
    for screen in QGuiApplication.screens():
        overlap = screen.availableGeometry().intersected(rect)
        if overlap.width() >= 120 and overlap.height() >= 60:
            area = overlap.width() * overlap.height()
            if area > best_area:
                best_area = area
                best = screen
    return best


def _on_screen(rect: QRect) -> bool:
    """At least a usable corner of the window is on some connected screen."""
    return _best_screen(rect) is not None


def _clamp_to_screen(rect: QRect, widget=None) -> QRect | None:
    """Clamp ``rect`` to the available geometry of its overlapping screen so size and title bar stay reachable."""
    screen = _best_screen(rect)
    if screen is None:
        return None
    avail = screen.availableGeometry()
    min_w = max(120, widget.minimumWidth()) if widget is not None else 120
    min_h = max(80, widget.minimumHeight()) if widget is not None else 80
    max_w = max(1, avail.width())
    max_h = max(1, avail.height())
    w = min(max(rect.width(), min_w), max_w)
    h = min(max(rect.height(), min_h), max_h)
    x = min(max(rect.x(), avail.left()), avail.right() - w + 1)
    y = min(max(rect.y(), avail.top()), avail.bottom() - h + 1)
    return QRect(x, y, w, h)


class _Keeper(QObject):
    def __init__(self, widget, config, name: str):
        super().__init__(widget)
        self._widget, self._config, self._name = widget, config, name
        self._dirty = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(400)
        self._timer.timeout.connect(self.save)
        widget.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self._widget:
            etype = event.type()
            if etype in (QEvent.Type.Move, QEvent.Type.Resize) and self._widget.isVisible():
                self._timer.start()
            elif etype == QEvent.Type.Close or (etype == QEvent.Type.Hide and not event.spontaneous()):
                self._timer.stop()
                self.save(persist=True)
        return False

    def save(self, *, persist: bool = False) -> None:
        if self._widget.isMinimized() or self._widget.isMaximized():
            return
        frame = self._widget.geometry()
        if frame.width() < 120 or frame.height() < 80:
            return
        saved = self._config.get(SETTING, {})
        saved = dict(saved) if isinstance(saved, dict) else {}
        value = [frame.x(), frame.y(), frame.width(), frame.height()]
        changed = saved.get(self._name) != value
        already_newest = bool(saved) and next(reversed(saved)) == self._name
        if changed or not already_newest:
            saved.pop(self._name, None)
            saved[self._name] = value
            while len(saved) > MAX_KINDS:
                saved.pop(next(iter(saved)))
            self._config.set(SETTING, saved)
            self._dirty = True
        if persist and self._dirty and hasattr(self._config, "save_settings"):
            self._dirty = False
            self._config.save_settings()


def remember_bounds(widget, config, name: str) -> None:
    """Restore the saved size and place of ``widget`` (clamped to its screen) and keep saving changes."""
    saved = config.get(SETTING, {})
    rect = _valid(saved.get(name)) if isinstance(saved, dict) else None
    clamped = _clamp_to_screen(rect, widget) if rect is not None else None
    if clamped is not None:
        widget.setGeometry(clamped)
    else:
        owner = widget.parentWidget()
        if owner is not None:
            if widget.testAttribute(Qt.WidgetAttribute.WA_Resized):
                size = widget.size()
            else:
                hint = widget.sizeHint()
                size = hint if hint.isValid() and hint.width() > 0 and hint.height() > 0 else widget.size()
            w, h = size.width(), size.height()
            owner_usable = owner.isVisible() and not owner.isMinimized()
            screen = (owner.screen() if owner_usable else None) or QGuiApplication.primaryScreen()
            if owner_usable:
                center = owner.frameGeometry().center()
            elif screen is not None:
                center = screen.availableGeometry().center()
            else:
                center = owner.frameGeometry().center()
            x = center.x() - w // 2
            y = center.y() - h // 2
            if screen is not None:
                avail = screen.availableGeometry()
                x = max(avail.left(), min(x, max(avail.left(), avail.right() - w + 1)))
                y = max(avail.top(), min(y, max(avail.top(), avail.bottom() - h + 1)))
            widget.move(x, y)
    _Keeper(widget, config, name)
