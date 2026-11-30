"""Song History window: every song heard, newest first, under day headings.

A window of its own (system title bar, movable and resizable anywhere, remembers its size and place).
Filter box with a count; Time | Artist | Title | Station | Source columns; always-visible scroll bar;
Enter or a double-click plays the station again; Delete removes; Ctrl+C copies; typing goes to the filter.
"""

from __future__ import annotations

import csv
import os
import tempfile
import threading
from concurrent.futures import CancelledError
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QPushButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .. import timefmt
from ..security import csv_cell
from .windowstate import remember_bounds
from .worker import run_io

HEADINGS = ("Time", "Artist", "Title", "Station", "Source")
ENTRY = Qt.UserRole
_FILTER_DEBOUNCE_THRESHOLD = 500
_FILTER_DEBOUNCE_MS = 140


class SongHistoryWindow(QWidget):
    def __init__(self, owner, history):
        super().__init__(owner, Qt.Window)
        self._owner = owner
        self._history = history
        self._sure = False                                   # Clear needs a second click
        self._closing = False
        self._loading = False
        self._rendered = False
        self._load_cancel = threading.Event()
        self._export_cancels: set[threading.Event] = set()
        self._shown: dict[int, dict] = {}                     # row token -> entry (Qt copies dicts stored in items)
        self._entry_cache: dict[int, tuple[dict, datetime, date, str, str]] = {}
        self._last_today: date | None = None
        self._last_filter: str = ""
        self._last_snapshot_len: int = 0
        self._last_first: dict | None = None
        self._last_last: dict | None = None
        self._visible_count: int = 0
        self._total_count: int = 0
        self.setObjectName("songHistory")
        self.setWindowTitle("Song History")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setMinimumSize(560, 340)
        self.resize(860, 560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        top = QHBoxLayout()
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Filter by song, artist, title or station…")
        self.filter.setClearButtonEnabled(True)
        self.filter.textChanged.connect(self._filter_changed)
        self.filter.returnPressed.connect(self._filter_immediate)
        self.filter.installEventFilter(self)
        self.count = QLabel()
        self.count.setEnabled(False)                         # muted by the theme
        top.addWidget(self.filter, 1)
        top.addWidget(self.count)
        layout.addLayout(top)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(len(HEADINGS))
        self.tree.setHeaderLabels(HEADINGS)
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._menu)
        self.tree.itemDoubleClicked.connect(lambda item, _c: self._play(item))
        head = self.tree.header()
        head.setStretchLastSection(False)
        head.setSectionResizeMode(QHeaderView.Interactive)
        for column, width in enumerate((92, 190, 260, 190, 130)):
            self.tree.setColumnWidth(column, width)
        head.setSectionResizeMode(2, QHeaderView.Stretch)
        self.tree.installEventFilter(self)
        layout.addWidget(self.tree, 1)

        buttons = QHBoxLayout()
        self.copy_button = QPushButton("Copy list")
        self.copy_button.setToolTip("Copy the songs shown, as text you can paste")
        self.copy_button.clicked.connect(self._copy_list)
        self.export_button = QPushButton("Export CSV…")
        self.export_button.clicked.connect(self._export)
        self.clear_button = QPushButton("Clear")
        self.clear_button.clicked.connect(self._clear)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        for button in (self.copy_button, self.export_button, self.clear_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        self.status = QLabel()
        self.status.setEnabled(False)
        buttons.addWidget(self.status)
        buttons.addWidget(close)
        layout.addLayout(buttons)

        self._find_shortcut = QShortcut(QKeySequence.Find, self)
        self._find_shortcut.activated.connect(self._focus_filter)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(120)
        self._timer.timeout.connect(self._on_live_changed)

        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(_FILTER_DEBOUNCE_MS)
        self._filter_timer.timeout.connect(self.refresh)

        remember_bounds(self, owner.config, "song_history")
        if getattr(self._history, "is_loaded", True):
            self.refresh()
        else:
            self._start_load()

    # ---- loading & entry metadata cache ----
    def _start_load(self) -> None:
        if self._loading or self._closing:
            return
        self._loading = True
        self.count.setText("")
        for button in (self.copy_button, self.export_button, self.clear_button):
            button.setEnabled(False)
        self.status.setText("Loading song history…")
        run_io(self._history.ensure_loaded, self._on_history_loaded, cancelled=self._load_cancel)

    def _on_history_loaded(self, result) -> None:
        self._loading = False
        if self._closing:
            return
        if isinstance(result, BaseException):
            if not isinstance(result, CancelledError):
                self.status.setText("Could not load song history.")
            return
        self.refresh()

    def _meta(self, entry: dict) -> tuple[datetime, date, str, str]:
        token = id(entry)
        cached = self._entry_cache.get(token)
        if cached is not None and cached[0] is entry:
            return cached[1], cached[2], cached[3], cached[4]
        moment = timefmt.from_epoch(entry["t"])
        day = moment.date()
        clock_str = timefmt.clock(moment)
        hay = f"{entry['song']} {entry['station']} {entry['service']}".lower()
        self._entry_cache[token] = (entry, moment, day, clock_str, hay)
        return moment, day, clock_str, hay

    # ---- content ----
    def _visible_entries(self, snapshot: list[dict] | None = None) -> list[dict]:
        if snapshot is None:
            if not getattr(self._history, "is_loaded", True):
                return []
            snapshot = self._history.snapshot()
        words = self.filter.text().lower().split()
        if not words:
            return list(reversed(snapshot))
        meta = self._meta
        if len(words) == 1:
            word = words[0]
            return [e for e in reversed(snapshot) if word in meta(e)[3]]
        out = []
        for entry in reversed(snapshot):
            hay = meta(entry)[3]
            if all(w in hay for w in words):
                out.append(entry)
        return out

    def _update_footer(self, visible: int, total: int, *, preserve_sure: bool = False) -> None:
        self.count.setText(f"{visible:,} of {total:,} songs" if visible != total else f"{total:,} songs")
        has = visible > 0
        self.copy_button.setEnabled(has)
        self.export_button.setEnabled(has and not self._export_cancels)
        self.clear_button.setEnabled(total > 0)
        if not (preserve_sure and self._sure and total > 0):
            self._sure = False
            self.clear_button.setText("Clear")
            if not visible:
                self.status.setText("Nothing heard yet — songs a station announces are saved here."
                                    if not total else "No song matches the filter.")
            else:
                self.status.setText("")

    def _try_incremental_append(self, snapshot: list[dict], today: date, *, preserve_sure: bool) -> bool:
        if not self._rendered or today != self._last_today:
            return False
        current_filter = self.filter.text()
        if current_filter != self._last_filter:
            return False
        old_len = self._last_snapshot_len
        new_len = len(snapshot)
        if new_len < old_len:
            return False
        if new_len == old_len:
            if old_len == 0 or (snapshot[0] is self._last_first and snapshot[-1] is self._last_last):
                return True
            return False
        if new_len - old_len > 64:
            return False
        if old_len > 0 and (snapshot[0] is not self._last_first or snapshot[old_len - 1] is not self._last_last):
            return False
        new_entries = snapshot[old_len:]
        prev_t = self._last_last["t"] if old_len > 0 and self._last_last is not None else float("-inf")
        for entry in new_entries:
            if entry["t"] < prev_t:
                return False
            prev_t = entry["t"]

        words = current_filter.lower().split()
        meta = self._meta
        group_font = None
        self.tree.setUpdatesEnabled(False)
        try:
            for entry in new_entries:
                moment, _day, clock_str, hay = meta(entry)
                if words and not all(w in hay for w in words):
                    continue
                heading = timefmt.day_heading(moment, today)
                top = self.tree.topLevelItem(0) if self.tree.topLevelItemCount() else None
                if top is None or top.text(0) != heading:
                    top = QTreeWidgetItem([heading])
                    top.setFlags(Qt.ItemIsEnabled)
                    if group_font is None:
                        group_font = self.tree.font()
                        group_font.setBold(True)
                    top.setFont(0, group_font)
                    self.tree.insertTopLevelItem(0, top)
                    top.setFirstColumnSpanned(True)
                    top.setExpanded(True)
                item = QTreeWidgetItem([clock_str, entry["artist"], entry["title"] or entry["song"],
                                        entry["station"], entry["service"]])
                token = id(entry)
                self._shown[token] = entry
                item.setData(0, ENTRY, token)
                item.setToolTip(2, entry["song"])
                top.insertChild(0, item)
                self._visible_count += 1
        finally:
            self.tree.setUpdatesEnabled(True)

        self._last_snapshot_len = new_len
        self._last_first = snapshot[0]
        self._last_last = snapshot[-1]
        self._total_count = new_len
        self._update_footer(self._visible_count, new_len, preserve_sure=preserve_sure)
        return True

    def refresh(self) -> None:
        """Rebuild the list (keeps the scroll place and the selection where it can)."""
        self._filter_timer.stop()
        self._refresh(preserve_sure=False, allow_incremental=False)

    def _refresh(self, *, preserve_sure: bool = False, allow_incremental: bool = False) -> None:
        if not getattr(self._history, "is_loaded", True):
            self._start_load()
            return
        self._loading = False
        snapshot = self._history.snapshot()
        today = date.today()
        if allow_incremental and self._try_incremental_append(snapshot, today, preserve_sure=preserve_sure):
            return

        bar = self.tree.verticalScrollBar()
        keep, place = {i.data(0, ENTRY) for i in self.tree.selectedItems() if i.data(0, ENTRY)}, bar.value()
        self._shown = {}
        entries = self._visible_entries(snapshot)
        total = len(snapshot)
        if len(self._entry_cache) > total + 1024:
            live_ids = {id(e) for e in snapshot}
            self._entry_cache = {k: v for k, v in self._entry_cache.items() if k in live_ids}

        meta = self._meta
        heading_cache: dict[date, str] = {}
        group_font = self.tree.font()
        group_font.setBold(True)
        self.tree.setUpdatesEnabled(False)
        try:
            self.tree.clear()
            group = None
            group_name = None
            for entry in entries:
                moment, day, clock_str, _hay = meta(entry)
                heading = heading_cache.get(day)
                if heading is None:
                    heading = timefmt.day_heading(moment, today)
                    heading_cache[day] = heading
                if heading != group_name:
                    group_name = heading
                    group = QTreeWidgetItem(self.tree, [heading])
                    group.setFlags(Qt.ItemIsEnabled)
                    group.setFont(0, group_font)
                    group.setFirstColumnSpanned(True)
                    group.setExpanded(True)
                item = QTreeWidgetItem(group, [clock_str, entry["artist"], entry["title"] or entry["song"],
                                               entry["station"], entry["service"]])
                token = id(entry)
                self._shown[token] = entry
                item.setData(0, ENTRY, token)
                item.setToolTip(2, entry["song"])
                if token in keep:
                    item.setSelected(True)
        finally:
            self.tree.setUpdatesEnabled(True)
        bar.setValue(place)
        self._rendered = True
        self._last_today = today
        self._last_filter = self.filter.text()
        self._last_snapshot_len = total
        self._last_first = snapshot[0] if total else None
        self._last_last = snapshot[-1] if total else None
        self._visible_count = len(entries)
        self._total_count = total
        self._update_footer(len(entries), total, preserve_sure=preserve_sure)

    def _on_live_changed(self) -> None:
        if not self._closing:
            self._refresh(preserve_sure=True, allow_incremental=True)

    def changed(self) -> None:
        """A new song was recorded (called by the main window); redraw shortly, once per burst."""
        if self.isVisible():
            self._timer.start()

    def _filter_changed(self, text: str) -> None:
        if not getattr(self._history, "is_loaded", True):
            return
        if not text.strip() or self._total_count <= _FILTER_DEBOUNCE_THRESHOLD:
            self._filter_timer.stop()
            self.refresh()
        else:
            self._filter_timer.start()

    def _filter_immediate(self) -> None:
        self._filter_timer.stop()
        self.refresh()

    def _focus_filter(self) -> None:
        self.filter.setFocus()
        self.filter.selectAll()

    def _selected(self) -> list[dict]:
        return [e for e in map(self._entry_of, self.tree.selectedItems()) if e]

    def _entry_of(self, item) -> dict | None:
        token = item.data(0, ENTRY) if item is not None else None
        return self._shown.get(token) if token else None

    # ---- keyboard ----
    def eventFilter(self, obj, event):
        flt = getattr(self, "filter", None)
        if obj is flt and flt is not None and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key_Escape and flt.text():
                flt.clear()
                return True
        tree = getattr(self, "tree", None)
        if obj is tree and tree is not None and event.type() == event.Type.KeyPress:
            key, text = event.key(), event.text()
            if key in (Qt.Key_Return, Qt.Key_Enter):
                items = self.tree.selectedItems()
                if items:
                    self._play(items[0])
                    return True
            elif key == Qt.Key_Delete:
                self._remove()
                return True
            elif event.matches(QKeySequence.Copy):
                self._copy_selected("song")
                return True
            elif key == Qt.Key_Home and not self.tree.selectedItems():
                self._select_edge(first=True)
                return True
            elif key == Qt.Key_End and not self.tree.selectedItems():
                self._select_edge(first=False)
                return True
            elif text and text.isprintable() and not (event.modifiers() & (Qt.ControlModifier | Qt.AltModifier)):
                self.filter.setFocus()
                self.filter.setText(self.filter.text() + text)
                return True
        return super().eventFilter(obj, event)

    def _select_edge(self, first: bool) -> None:
        groups = self.tree.topLevelItemCount()
        if not groups:
            return
        group = self.tree.topLevelItem(0 if first else groups - 1)
        item = group.child(0 if first else group.childCount() - 1)
        if item is not None:
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)

    # ---- actions ----
    def _play(self, item) -> None:
        entry = self._entry_of(item)
        if not entry:
            return
        row = entry.get("row")
        if not row:
            self.status.setText("This song was heard before stations were saved with it; it cannot be played again.")
            return
        self._owner._play_row(dict(row))

    def _remove(self) -> None:
        picked = self._selected()
        if picked:
            for entry in picked:
                self._entry_cache.pop(id(entry), None)
            self._history.remove(picked)
            self.refresh()

    def _text_of(self, entry: dict, part: str) -> str:
        return {"song": entry["song"], "artist": entry["artist"], "title": entry["title"],
                "station": entry["station"]}.get(part, "")

    def _copy_selected(self, part: str) -> None:
        text = "\n".join(self._text_of(e, part) for e in self._selected() if self._text_of(e, part))
        if text:
            QGuiApplication.clipboard().setText(text)
            self.status.setText("Copied.")

    def _menu(self, pos: QPoint) -> None:
        item = self.tree.itemAt(pos)
        entry = self._entry_of(item)
        if entry is None:
            return
        if not item.isSelected():
            self.tree.clearSelection()
            item.setSelected(True)
        self.tree.setToolTip("")
        menu = QMenu(self)
        try:
            play = menu.addAction("Play this station")
            play.setEnabled(bool(entry.get("row")))
            play.triggered.connect(lambda: self._play(item))
            from ..websearch import open_search
            search = menu.addAction("Search the web for this song")
            search.setEnabled(bool(entry.get("song")))
            search.triggered.connect(lambda: open_search(entry["song"]))
            menu.addSeparator()
            for label, part in (("Copy song", "song"), ("Copy artist", "artist"), ("Copy title", "title"),
                                ("Copy station", "station")):
                action = QAction(label, menu)
                action.triggered.connect(lambda _=False, p=part: self._copy_selected(p))
                menu.addAction(action)
            menu.addSeparator()
            remove = menu.addAction("Remove from history")
            remove.triggered.connect(self._remove)
            menu.exec(self.tree.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def _rows(self) -> list[list[str]]:
        meta = self._meta
        return [[timefmt.stamp(meta(e)[0]), e["artist"], e["title"] or e["song"], e["station"],
                 e["service"]] for e in self._visible_entries()]

    def _copy_list(self) -> None:
        lines = ["\t".join(row) for row in self._rows()]
        QGuiApplication.clipboard().setText("\n".join(["\t".join(HEADINGS)] + lines))
        self.status.setText(f"Copied {len(lines):,} songs.")

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export song history", "song-history.csv", "CSV files (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        destination = Path(path)
        rows = self._rows()
        count = len(rows)
        config = getattr(self._owner, "config", None)
        secrets = getattr(config, "secrets", None)
        secret_snapshot = secrets.redaction_values(load_keyring=False) if secrets is not None else ()
        cancel = threading.Event()
        self._export_cancels.add(cancel)
        self.export_button.setEnabled(False)
        self.status.setText(f"Exporting {count:,} songs…")

        def write_csv() -> int:
            if cancel.is_set():
                raise CancelledError("Song history export cancelled")
            if destination.is_symlink():
                raise OSError("Refusing to overwrite a symbolic link")
            fd = None
            temporary = None
            try:
                fd, temporary = tempfile.mkstemp(
                    prefix=destination.name + ".",
                    suffix=".tmp",
                    dir=str(destination.parent),
                )
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                    fd = None
                    writer = csv.writer(handle)
                    writer.writerow(HEADINGS)
                    for row in rows:
                        if cancel.is_set():
                            raise CancelledError("Song history export cancelled")
                        writer.writerow([csv_cell(cell, secret_snapshot) for cell in row])
                    handle.flush()
                    os.fsync(handle.fileno())
                if cancel.is_set():
                    raise CancelledError("Song history export cancelled")
                if destination.is_symlink():
                    raise OSError("Refusing to overwrite a symbolic link")
                os.replace(temporary, destination)
                temporary = None
                return count
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass

        run_io(write_csv, lambda result, c=cancel: self._on_export_finished(c, result), cancelled=cancel)

    def _on_export_finished(self, cancel: threading.Event, result) -> None:
        self._export_cancels.discard(cancel)
        if self._closing:
            return
        self.export_button.setEnabled(self._visible_count > 0 and not self._export_cancels)
        if isinstance(result, BaseException):
            if not isinstance(result, CancelledError):
                config = getattr(self._owner, "config", None)
                detail = config.redact(result) if config is not None else str(result)
                self.status.setText(f"Could not save: {detail}")
            return
        self.status.setText(f"Exported {int(result):,} songs.")

    def _clear(self) -> None:
        if not self._sure:
            self._sure = True
            self.clear_button.setText("Click again to clear all")
            self.status.setText("This removes every saved song.")
            return
        removed = self._history.clear()
        self._entry_cache.clear()
        self.refresh()
        self.status.setText(f"Cleared {removed:,} songs.")

    def closeEvent(self, event) -> None:
        self._closing = True
        self._timer.stop()
        self._filter_timer.stop()
        self._load_cancel.set()
        for cancel in tuple(self._export_cancels):
            cancel.set()
        self._export_cancels.clear()
        self._entry_cache.clear()
        self._owner._song_window = None
        super().closeEvent(event)

