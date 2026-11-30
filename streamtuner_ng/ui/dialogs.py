"""The app's standard popup look: a frameless **card with a grey border and a drop
shadow** (DESIGN — "standard dialog style"). All our dialogs use this so popups are
consistent. Add content to `self.body` (a QVBoxLayout). Draggable by the card.
"""

from __future__ import annotations

from html import escape

from ..security import copy_url, display_url, valid_url
from ..timefmt import local_stamp

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QGraphicsDropShadowEffect, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QSizeGrip, QVBoxLayout, QWidget,
)

BORDER = "rgb(120,120,120)"   # the standard grey border for boxes
MAX_LOCAL_BATCH_URLS = 1000


def _card_colors(mode: str) -> tuple[str, str]:
    from . import theme
    return theme.dialog_colors(mode)


class _InfoScrollArea(QScrollArea):
    """Scroll area with a bounded initial height so Station Info buttons stay on-screen."""

    def __init__(self, pref_h: int, max_h: int):
        super().__init__()
        self._pref_h = pref_h
        self._max_h = max_h
        self.setMaximumHeight(max_h)

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(min(max(self._pref_h + 8, 60), self._max_h))
        return hint


class StyledDialog(QDialog):
    """Frameless dialog rendered as a bordered card with a drop shadow."""

    def __init__(self, parent=None, title: str = "", mode: str = "dark", bounds_name: str | None = None):
        super().__init__(parent)
        self.mode = mode
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        bg, self.text_col = _card_colors(mode)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(30, 30, 30, 30)          # room for the shadow
        self.card = QFrame()
        self.card.setObjectName("dialogCard")
        self.card.setAttribute(Qt.WA_StyledBackground, True)   # ensure the stylesheet bg paints
        self.card.setStyleSheet(
            f"#dialogCard {{ background: {bg}; border: 1px solid {BORDER}; border-radius: 12px; }}"
        )
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(48)
        shadow.setOffset(0, 10)
        shadow.setColor(QColor(0, 0, 0, 200))
        self.card.setGraphicsEffect(shadow)
        outer.addWidget(self.card)

        self.body = QVBoxLayout(self.card)
        self.body.setContentsMargins(26, 22, 26, 20)
        self.body.setSpacing(12)
        if title:
            t = QLabel(f"<b>{escape(title)}</b>")
            t.setProperty("stRole", "title")
            t.setStyleSheet(f"font-size:16px; color:{self.text_col};")
            self.body.addWidget(t)
        self._drag = None
        self._title = title
        self._explicit_bounds_name = bounds_name
        self._grip = QSizeGrip(self)                       # drag the corner to resize; the size is remembered
        self._grip.setFixedSize(18, 18)
        self._grip.raise_()

    def _bounds_name(self) -> str:
        """Which kind of dialog this is, for remembering its size and place."""
        if self._explicit_bounds_name:
            return self._explicit_bounds_name
        import re
        name = re.sub(r"[^a-z0-9]+", "_", (self._title or type(self).__name__).lower()).strip("_")
        return f"dialog_{name[:40] or 'dialog'}"

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, "_grip", None) is not None:
            self._grip.move(self.width() - self._grip.width() - 26, self.height() - self._grip.height() - 26)
            self._grip.raise_()

    def add_buttons(self, *buttons: QPushButton) -> None:
        row = QHBoxLayout()
        row.addStretch(1)
        for b in buttons:
            row.addWidget(b)
        self.body.addLayout(row)

    def exec(self) -> int:
        from .windowstate import remember_bounds
        config = getattr(self.parent(), "config", None)
        if config is not None:
            remember_bounds(self, config, self._bounds_name())   # opens where it was left, at the size it was left
        try:
            return super().exec()
        finally:
            # Keep return-value fields alive until the caller has read them, then
            # release the parent-owned widget tree at the next event-loop turn.
            self._dispose_after_exec()

    def _dispose_after_exec(self) -> None:
        self.deleteLater()

    def apply_theme(self, mode: str) -> None:
        """Refresh this card's explicit colors after a real theme change."""
        old_text = self.text_col
        self.mode = mode
        bg, self.text_col = _card_colors(mode)
        self.card.setStyleSheet(
            f"#dialogCard {{ background: {bg}; border: 1px solid {BORDER}; border-radius: 12px; }}"
        )
        for widget in self.findChildren(QWidget):
            role = widget.property("stRole")
            if role == "muted":
                continue
            if role == "title":
                widget.setStyleSheet(f"font-size:16px; color:{self.text_col};")
                continue
            if role == "mono":
                widget.setStyleSheet(f"font-family: monospace; color:{self.text_col};")
                continue
            if role == "primary":
                widget.setStyleSheet(f"color:{self.text_col};")
                continue
            sheet = widget.styleSheet()
            if old_text and old_text in sheet:
                widget.setStyleSheet(sheet.replace(old_text, self.text_col))

    # frameless windows can't be moved by a title bar -> let the card drag the dialog
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            handle = self.windowHandle()
            if handle is not None and handle.startSystemMove():     # the window manager moves it (works on Wayland too)
                self._drag = None
                return
            self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseReleaseEvent(self, e):
        self._drag = None

    def mouseMoveEvent(self, e):
        if self._drag is not None and (e.buttons() & Qt.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag)


def new_station(parent, mode: str):
    """Collect one named stream or a newline-separated batch for Local."""
    dlg = StyledDialog(parent, "Add Stations to Local", mode, bounds_name="dialog_add_stations_to_local")
    dlg.card.setMinimumWidth(480)
    name = QLineEdit()
    name.setObjectName("localStationName")
    name.setPlaceholderText("Name")
    name_label = QLabel("Name (optional)")
    name_label.setBuddy(name)
    url = QLineEdit()
    url.setObjectName("localStationUrl")
    url.setAccessibleName("Direct stream URL")
    url.setPlaceholderText("https://radio.example/live.mp3")
    url_label = QLabel("Stream URL")
    url_label.setBuddy(url)
    batch_toggle = QCheckBox("Add multiple URLs")
    batch_toggle.setObjectName("localStationBatchToggle")
    batch_toggle.setToolTip("Paste one direct stream URL per line")
    batch_label = QLabel("Enter the actual stream URL, not the station or website page.")
    batch_label.setWordWrap(True)
    batch_urls = QPlainTextEdit()
    batch_urls.setObjectName("localStationBatchUrls")
    batch_urls.setAccessibleName("Direct stream URLs, one per line")
    batch_label.setBuddy(batch_urls)
    batch_urls.setPlaceholderText("https://radio.example/live.mp3\nhttps://another.example/stream")
    batch_urls.setMinimumHeight(190)
    # Keep the optional single-station name above its field, while leaving the
    # bulk editor room for pasted lists.
    dlg.body.addWidget(name_label)
    dlg.body.addWidget(name)
    dlg.body.addWidget(url_label)
    dlg.body.addWidget(url)
    dlg.body.addWidget(batch_toggle)
    dlg.body.addWidget(batch_label)
    dlg.body.addWidget(batch_urls)
    for label in (name_label, url_label, batch_label):
        label.setProperty("stRole", "primary")
        label.setStyleSheet(f"color:{dlg.text_col};")
    batch_urls.hide()
    ok, cancel = QPushButton("Add"), QPushButton("Cancel")
    ok.setObjectName("localStationAdd")
    cancel.setObjectName("localStationCancel")
    ok.setDefault(True)
    problem = QLabel()
    problem.setTextFormat(Qt.PlainText)
    problem.setWordWrap(True)
    problem.setProperty("stRole", "primary")
    problem.setStyleSheet(f"color:{dlg.text_col};")
    dlg.body.addWidget(problem)

    def set_mode(is_batch: bool) -> None:
        name_label.setVisible(not is_batch)
        name.setVisible(not is_batch)
        url_label.setVisible(not is_batch)
        url.setVisible(not is_batch)
        batch_label.setText("Paste actual stream URLs, one per line (not station or website pages)."
                            if is_batch else "Enter the actual stream URL, not the station or website page.")
        batch_urls.setVisible(is_batch)

    batch_toggle.toggled.connect(set_mode)

    def submit():
        problem.clear()
        if batch_toggle.isChecked():
            lines = [(number, line.strip()) for number, line in enumerate(batch_urls.toPlainText().splitlines(), 1)
                     if line.strip()]
            if not lines:
                problem.setText("Paste at least one direct stream URL.")
                batch_urls.setFocus()
                return
            if len(lines) > MAX_LOCAL_BATCH_URLS:
                problem.setText(f"You can add up to {MAX_LOCAL_BATCH_URLS:,} stream URLs at once.")
                batch_urls.setFocus()
                return
            invalid = next((number for number, value in lines if not valid_url(value, token=True)), None)
            if invalid is not None:
                problem.setText(f"Line {invalid} is not a supported stream URL. Invalid lists are not saved.")
                batch_urls.setFocus()
                return
            dlg.station_input = {"bulk": True, "name": "", "urls": [value for _number, value in lines]}
        else:
            value = url.text().strip()
            if not valid_url(value, token=True):
                problem.setText("Enter a direct HTTP(S), ICY or MMSH stream URL, not a station website page.")
                url.setFocus()
                return
            dlg.station_input = {"bulk": False, "name": name.text().strip(), "urls": [value]}
        dlg.accept()

    ok.clicked.connect(submit)
    cancel.clicked.connect(dlg.reject)
    url.returnPressed.connect(submit)
    batch_urls.setTabChangesFocus(True)
    dlg.add_buttons(cancel, ok)
    if dlg.exec():
        return getattr(dlg, "station_input", None)
    return None


def info(parent, mode: str, title: str, text: str) -> None:
    """Styled information popup (replaces QMessageBox.information)."""
    dlg = StyledDialog(parent, title, mode, bounds_name="dialog_info")
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setWordWrap(True)
    lbl.setProperty("stRole", "primary")
    lbl.setStyleSheet(f"color:{dlg.text_col};")
    dlg.body.addWidget(lbl)
    close = QPushButton("Close")
    close.clicked.connect(dlg.accept)
    dlg.add_buttons(close)
    dlg.exec()


def log_viewer(parent, mode: str, title: str, text: str, empty: str, on_clear=None) -> None:
    """Scrollable, selectable log with Copy and Clear — for plugin authors debugging a script."""
    dlg = StyledDialog(parent, title, mode, bounds_name="log_viewer")
    dlg.card.setMinimumWidth(680)
    view = QPlainTextEdit()
    view.setReadOnly(True)
    view.setLineWrapMode(QPlainTextEdit.NoWrap)
    view.setMinimumHeight(300)
    view.setProperty("stRole", "mono")
    view.setStyleSheet(f"font-family: monospace; color:{dlg.text_col};")
    has_log = bool(text)
    view.setPlainText(text or empty)
    view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())   # newest entries last
    dlg.body.addWidget(view)
    copy, clear, close = QPushButton("Copy"), QPushButton("Clear"), QPushButton("Close")

    def do_copy():
        QApplication.clipboard().setText(view.toPlainText() if has_log else "")

    def do_clear():
        nonlocal has_log
        if on_clear:
            on_clear()
        has_log = False
        view.setPlainText(empty)

    copy.clicked.connect(do_copy)
    clear.clicked.connect(do_clear)
    close.clicked.connect(dlg.accept)
    dlg.add_buttons(copy, clear, close)
    dlg.exec()


def confirm(parent, mode: str, title: str, text: str) -> bool:
    """Styled Yes / Cancel confirmation. Returns True only if confirmed."""
    dlg = StyledDialog(parent, title, mode, bounds_name="dialog_confirm")
    dlg.card.setMinimumWidth(360)
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setWordWrap(True)
    lbl.setProperty("stRole", "primary")
    lbl.setStyleSheet(f"color:{dlg.text_col};")
    dlg.body.addWidget(lbl)
    cancel, yes = QPushButton("Cancel"), QPushButton("Yes")
    cancel.clicked.connect(dlg.reject)
    yes.clicked.connect(dlg.accept)
    dlg.add_buttons(cancel, yes)
    return bool(dlg.exec())


def station_info(parent, mode: str, row: dict, extra_labels: dict | None = None,
                 extra_types: dict | None = None) -> None:
    """Styled per-station info card: Name / Genre / Bitrate·Codec / Country / URL, one
    per line (selectable), with a Copy URL button."""
    dlg = StyledDialog(parent, row.get("title") or "Station", mode, bounds_name="station_info")
    dlg.card.setMinimumWidth(500)          # a wide rectangle — let long URLs breathe
    codec = (row.get("format", "") or "").replace("audio/", "").replace("mpeg", "mp3")
    bitcodec = " · ".join(p for p in (f"{row['bitrate']}k" if row.get("bitrate") else "", codec) if p)

    def _num(v):
        try:
            return f"{int(v):,}"
        except (TypeError, ValueError):
            return str(v or "")

    fields = [
        ("Name", row.get("title", "")),
        ("Description", row.get("description", "")),
        ("Now Playing", row.get("playing", "")),
        ("Genre", row.get("genre", "")),
        ("Bitrate / Codec", bitcodec),
        ("Country", row.get("country", "")),
        ("Listeners", _num(row.get("listeners")) if row.get("listeners") else ""),
        ("Votes", _num(row.get("votes")) if row.get("votes") else ""),
        ("Homepage", row.get("homepage", "")),
        ("URL", row.get("url", "")),
    ]
    for key, value in (row.get("extra") or {}).items():           # columns added by the service
        label = (extra_labels or {}).get(key) or str(key).replace("_", " ").title()
        if (extra_types or {}).get(key) == "date":
            value = local_stamp(value)                     # kept as UTC underneath, shown in the computer's time
        fields.insert(len(fields) - 2, (label, value))
    content = QWidget()
    content.setAutoFillBackground(False)
    grid = QGridLayout(content)
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(14)
    r = 0
    for key, val in fields:
        if not str(val).strip():
            continue
        k = QLabel(f"<b>{escape(str(key))}</b>")
        k.setProperty("stRole", "primary")
        k.setStyleSheet(f"color:{dlg.text_col};")
        v = QLabel(display_url(str(val)) if key in ("URL", "Homepage") else str(val))
        v.setTextFormat(Qt.PlainText)
        v.setProperty("stRole", "primary")
        v.setStyleSheet(f"color:{dlg.text_col};")
        v.setWordWrap(True)
        v.setTextInteractionFlags(Qt.TextSelectableByMouse)
        grid.addWidget(k, r, 0, Qt.AlignTop)
        grid.addWidget(v, r, 1)
        r += 1
    grid.setColumnStretch(1, 1)
    screen = (parent.screen() if parent is not None and hasattr(parent, "screen") else None) or QApplication.primaryScreen()
    max_h = min(520, max(220, screen.availableGeometry().height() - 240)) if screen is not None else 480
    pref_h = content.heightForWidth(448) if content.hasHeightForWidth() else content.sizeHint().height()
    if pref_h <= 0:
        pref_h = content.sizeHint().height()
    scroll = _InfoScrollArea(pref_h, max_h)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
    scroll.viewport().setAutoFillBackground(False)
    scroll.setWidget(content)
    dlg.body.addWidget(scroll, 1)
    copy = QPushButton("Copy URL")
    copy.clicked.connect(lambda: QApplication.clipboard().setText(copy_url(row.get("url", ""))))
    close = QPushButton("Close")
    close.clicked.connect(dlg.accept)
    from ..websearch import open_search, song_of, station_of
    searches = []
    if song_of(row):
        song_button = QPushButton("Search song")
        song_button.setToolTip("Search the web for the song playing now")
        song_button.clicked.connect(lambda: open_search(song_of(row)))
        searches.append(song_button)
    if station_of(row):
        station_button = QPushButton("Search station")
        station_button.setToolTip("Search the web for this station's name")
        station_button.clicked.connect(lambda: open_search(station_of(row)))
        searches.append(station_button)
    dlg.add_buttons(copy, *searches, close)
    dlg.exec()


def open_location(parent, mode: str):
    """Styled 'Open Location' dialog — enter a stream URL to play. Returns url or None."""
    dlg = StyledDialog(parent, "Open Location", mode, bounds_name="dialog_open_location")
    lbl = QLabel("Enter a stream URL to play:")
    lbl.setProperty("stRole", "primary")
    lbl.setStyleSheet(f"color:{dlg.text_col};")
    url = QLineEdit()
    url.setPlaceholderText("http://…  (mp3 / aac / ogg / pls / m3u)")
    url.setMinimumWidth(400)
    dlg.body.addWidget(lbl)
    dlg.body.addWidget(url)
    play, cancel = QPushButton("Play"), QPushButton("Cancel")
    play.setDefault(True)
    problem = QLabel()
    problem.setTextFormat(Qt.PlainText)
    problem.setWordWrap(True)
    problem.setProperty("stRole", "primary")
    problem.setStyleSheet(f"color:{dlg.text_col};")
    dlg.body.addWidget(problem)

    def submit():
        problem.clear()
        if valid_url(url.text().strip(), token=False):
            dlg.accept()
        else:
            problem.setText("Enter a supported HTTP(S), ICY or MMSH network stream URL.")
            url.setFocus()

    play.clicked.connect(submit)
    cancel.clicked.connect(dlg.reject)
    url.returnPressed.connect(submit)
    dlg.add_buttons(cancel, play)
    if dlg.exec() and url.text().strip():
        return url.text().strip()
    return None
