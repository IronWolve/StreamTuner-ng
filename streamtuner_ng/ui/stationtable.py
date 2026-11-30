"""The station table: type-ahead jump, tooltips for clipped cells, smooth sideways scrolling.

Click a column header (or any cell) and start typing: the table jumps to the first row whose
text in that column starts with what you typed, and a small pill shows what is being matched.
"""

from __future__ import annotations

from html import escape

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import QAbstractItemView, QLabel, QTableView, QToolTip

FIND_TIMEOUT_MS = 1400        # the typed text is forgotten after this much idle time
FIT_SAMPLE_LIMIT = 1000       # max rows measured per column during "Fit to contents"
FIT_MAX_WIDTH = 460
_MODIFIER_KEYS = (Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_AltGr,
                  Qt.Key_CapsLock, Qt.Key_NumLock, Qt.Key_ScrollLock)


class StationTable(QTableView):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._buffer = ""
        self._find_col = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(FIND_TIMEOUT_MS)
        self._timer.timeout.connect(self.end_find)
        self._pill = QLabel(self.viewport())
        self._pill.setObjectName("findPill")
        self._pill.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._pill.hide()

        # Long and wide lists both scroll: bars appear as needed, sideways in pixels (not a
        # whole column at a time), and clipped text is never wrapped.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setTextElideMode(Qt.ElideRight)
        self.setWordWrap(False)
        self.setCornerButtonEnabled(False)
        self.horizontalHeader().sectionClicked.connect(self.set_find_column)
        self.clicked.connect(lambda index: self.set_find_column(index.column()))

    # ---- bounded column sizing ("Fit to contents") ----
    def sizeHintForColumn(self, column: int) -> int:
        """Measure header + at most FIT_SAMPLE_LIMIT rows (viewport first, then head) with
        deduplication and early exit at FIT_MAX_WIDTH so 100k-row tables fit in milliseconds."""
        model = self.model()
        if model is None or not (0 <= column < model.columnCount()):
            return -1
        fm = self.fontMetrics()
        header_text = str(model.headerData(column, Qt.Horizontal, Qt.DisplayRole) or "")
        best = min(FIT_MAX_WIDTH, fm.horizontalAdvance(header_text) + 28)
        if best >= FIT_MAX_WIDTH:
            return FIT_MAX_WIDTH
        total = model.rowCount()
        if total <= 0:
            return best
        pad = 16 + (self.iconSize().width() + 8 if column == 0 else 0)
        sample: list[int] = []
        seen_rows: set[int] = set()
        top_row = self.rowAt(0)
        if top_row >= 0:
            vh = self.viewport().height()
            bot_row = self.rowAt(max(0, vh - 1))
            if bot_row < 0:
                row_h = max(1, self.verticalHeader().defaultSectionSize())
                bot_row = min(total - 1, top_row + max(1, vh // row_h) + 2)
            for r in range(top_row, min(total, bot_row + 1)):
                if len(sample) >= FIT_SAMPLE_LIMIT:
                    break
                seen_rows.add(r)
                sample.append(r)
        if len(sample) < FIT_SAMPLE_LIMIT:
            for r in range(total):
                if r not in seen_rows:
                    sample.append(r)
                    if len(sample) >= FIT_SAMPLE_LIMIT:
                        break
        seen_text: set[str] = set()
        advance = fm.horizontalAdvance
        for r in sample:
            val = model.data(model.index(r, column), Qt.DisplayRole)
            if not val:
                continue
            text = val if type(val) is str else str(val)
            if text in seen_text:
                continue
            seen_text.add(text)
            w = advance(text) + pad
            if w > best:
                best = w
                if best >= FIT_MAX_WIDTH:
                    return FIT_MAX_WIDTH
        return best

    # ---- which column type-ahead searches ----
    def set_find_column(self, column: int) -> None:
        if column >= 0 and column != self._find_col:
            self._find_col = column
            self.end_find()

    def reset_find_column(self) -> None:
        self._find_col = 0
        self.end_find()

    def find_column(self) -> int:
        model = self.model()
        if model is None:
            return 0
        col = self._find_col
        if not 0 <= col < model.columnCount() or self.isColumnHidden(col):
            return 0
        return col

    # ---- keyboard ----
    def event(self, ev):
        # Space is the window's play/pause key and Esc clears the search box; once a word is being
        # typed here, both belong to the table (space joins the word, Esc forgets it).
        if (ev.type() == QEvent.ShortcutOverride and self._buffer
                and (self._typed_text(ev) or ev.key() == Qt.Key_Escape)):
            ev.accept()
            return True
        return super().event(ev)

    @staticmethod
    def _typed_text(ev) -> str:
        text = ev.text()
        if (text and text.isprintable()
                and not ev.modifiers() & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)):
            return text
        return ""

    def keyPressEvent(self, ev):
        key = ev.key()
        if key in _MODIFIER_KEYS:
            return super().keyPressEvent(ev)
        text = self._typed_text(ev)
        if text and (self._buffer or not text.isspace()):
            self._type(text)
            ev.accept()
            return
        if self._buffer and key == Qt.Key_Backspace:
            self._buffer = self._buffer[:-1]
            if self._buffer:
                self._timer.start()
                self._jump(backspacing=True)
            else:
                self.end_find()
            ev.accept()
            return
        if self._buffer and key == Qt.Key_Escape:
            self.end_find()
            ev.accept()
            return
        self.end_find()
        super().keyPressEvent(ev)

    def focusOutEvent(self, ev):
        self.end_find()
        super().focusOutEvent(ev)

    def _type(self, text: str) -> None:
        first = not self._buffer
        self._buffer += text
        self._timer.start()
        self._jump(first=first)

    def _jump(self, *, first: bool = False, backspacing: bool = False) -> None:
        proxy = self.model()
        if proxy is None:
            self._show_pill(False)
            return
        count = proxy.rowCount()
        if not count:
            self._show_pill(False)
            return
        source = proxy.sourceModel() if hasattr(proxy, "sourceModel") else proxy
        if source is None:
            self._show_pill(False)
            return
        col = self.find_column()
        cols = source.columns()
        if not 0 <= col < len(cols):
            self._show_pill(False)
            return
        field = cols[col][1]
        needle = self._buffer.casefold()
        cycle = (not backspacing) and len(needle) > 1 and needle == needle[0] * len(needle)    # "bbb" steps through the b's
        if cycle:
            needle = needle[0]
        current = self.currentIndex().row() if self.currentIndex().isValid() else -1

        order = getattr(proxy, "_order", None)
        if order is None:
            if (hasattr(proxy, "sortColumn") and proxy.sortColumn() < 0
                    and count == source.rowCount()):
                order = range(count)
            else:
                order = [proxy.mapToSource(proxy.index(r, 0)).row() for r in range(count)]

        if cycle:
            start = (current + 1) % count
        elif first and current >= 0 and source.find_prefix_row((order[current],), field, needle) is not None:
            start = (current + 1) % count        # already on a match: move on to the next one
        elif first or current < 0:
            start = 0                            # a fresh word starts at the top of the list
        else:
            start = current                      # typing on (or backspacing): stay if still matching

        hit = source.find_prefix_row(order, field, needle, start=start)
        if hit is not None:
            self._go_to(hit, col)
            self._show_pill(True)
            return
        self._show_pill(False)

    def _go_to(self, row: int, col: int) -> None:
        proxy = self.model()
        if proxy is None:
            return
        index = proxy.index(row, col)
        vr = self.visualRect(index)
        seen = vr.isValid() and 0 <= vr.top() and vr.bottom() <= self.viewport().height()
        self.setCurrentIndex(index)
        self.scrollTo(index, QAbstractItemView.EnsureVisible)
        if not seen:                             # a long jump lands mid-screen, not on the edge
            page = max(1, self.viewport().height() // max(1, self.rowHeight(row)))
            self.verticalScrollBar().setValue(max(0, row - page // 2))

    def end_find(self) -> None:
        self._buffer = ""
        self._timer.stop()
        self._pill.hide()

    # ---- the small "Find in Genre: ro" pill ----
    def _show_pill(self, found: bool) -> None:
        model = self.model()
        label = (model.headerData(self.find_column(), Qt.Horizontal) or "") if model is not None else ""
        self._pill.setText(f"Find in {label}:  {self._buffer}" + ("" if found else "   ·   no match"))
        self._pill.setProperty("nomatch", not found)
        self._pill.style().unpolish(self._pill)
        self._pill.style().polish(self._pill)
        self._place_pill()
        self._pill.show()
        self._pill.raise_()

    def _place_pill(self) -> None:
        self._pill.adjustSize()
        view = self.viewport()
        self._pill.move(12, max(0, view.height() - self._pill.height() - 12))

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if self._pill.isVisible():
            self._place_pill()

    # ---- tooltips only where the text is clipped ----
    def viewportEvent(self, ev):
        if ev.type() == QEvent.ToolTip:
            index = self.indexAt(ev.pos())
            text = str(index.data(Qt.DisplayRole) or "") if index.isValid() else ""
            room = self.columnWidth(index.column()) - 16 if index.isValid() else 0
            if index.isValid() and index.column() == 0:
                room -= self.iconSize().width() + 4
            if text and QFontMetrics(self.font()).horizontalAdvance(text) > room:
                QToolTip.showText(ev.globalPos(), f"<p>{escape(text)}</p>", self.viewport(),
                                  self.visualRect(index))
            else:
                QToolTip.hideText()
            return True
        return super().viewportEvent(ev)
