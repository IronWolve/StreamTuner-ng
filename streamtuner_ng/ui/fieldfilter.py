"""Per-field filters for the station table: text contains / picked values, number from-to, date since.

Filters belong to a feed, last for the session, combine with each other and with the quick filter box,
and narrow the stations loaded so far. A filter spec is a small dict:
``{"contains": str}`` and/or ``{"values": [str]}`` (text), ``{"min": n, "max": n}`` (number), ``{"since": "YYYY-MM-DD"}`` (date).
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import math

from PySide6.QtCore import (
    QAbstractItemModel, QAbstractProxyModel, QModelIndex, QRegularExpression, Qt,
)

from ..timefmt import parse_utc
from .models import FILTER_ROLE, SORT_ROLE, StationModel, _HANDLED_ROLES

NUMBER_FIELDS = frozenset({"bitrate", "votes", "listeners"})
MAX_PICK = 300


def field_kind(model, field: str) -> str:
    """'number', 'date' or 'text' for a table field."""
    typed = model.column_type(field)
    if typed in ("int", "float"):
        return "number"
    if typed == "date":
        return "date"
    return "number" if field in NUMBER_FIELDS else "text"


def parse_number(text: str) -> float | None:
    if isinstance(text, bool):
        return None
    try:
        value = float(str(text).replace(",", "").strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_day(text: str) -> datetime | None:
    s = str(text or "").strip()
    if not s:
        return None
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            return datetime(int(s[0:4]), int(s[5:7]), int(s[8:10]))
        except ValueError:
            return None
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None


def clean_spec(kind: str, spec: dict | None) -> dict | None:
    """Drop empty parts; None when nothing is left to filter by."""
    if not spec:
        return None
    out: dict = {}
    if kind == "text":
        contains = str(spec.get("contains", "")).strip()
        if contains:
            out["contains"] = contains
        values = [s for v in spec.get("values", ()) if (s := str(v).strip())]
        if values:
            out["values"] = values
    elif kind == "number":
        for key in ("min", "max"):
            val = spec.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                if math.isfinite(fval):
                    out[key] = fval
    elif kind == "date":
        if parse_day(spec.get("since", "")) is not None:
            out["since"] = str(spec["since"]).strip()
    return out or None


def compile_spec(kind: str, spec: dict) -> dict:
    """A filter spec with its lowercased text, value set and day worked out once, so that testing a row
    (done for every row, on every keystroke) does no repeated work."""
    out = dict(spec)
    if kind == "text":
        if "contains" in spec:
            out["_contains_cf"] = str(spec["contains"]).strip().casefold()
        if "values" in spec:
            out["_values_cf"] = frozenset(s.casefold() for v in spec["values"] if (s := str(v).strip()))
    elif kind == "date":
        since_dt = parse_day(spec.get("since", ""))
        out["_since_dt"] = since_dt
        out["_since_iso"] = since_dt.strftime("%Y-%m-%d") if since_dt is not None else None
    return out


def _matches_date_raw(raw, since: datetime | None, since_iso: str | None, valid_iso_cache: dict | None = None) -> bool:
    if since is None or raw is None or raw == "":
        return False
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return False
        # Bare calendar date (YYYY-MM-DD, no time of day): compare directly without UTC->local shift.
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            if valid_iso_cache is not None:
                ok = valid_iso_cache.get(s)
                if ok is None:
                    try:
                        datetime(int(s[0:4]), int(s[5:7]), int(s[8:10]))
                        ok = True
                    except ValueError:
                        ok = False
                    valid_iso_cache[s] = ok
            else:
                try:
                    datetime(int(s[0:4]), int(s[5:7]), int(s[8:10]))
                    ok = True
                except ValueError:
                    ok = False
            if not ok:
                return False
            iso_cut = since_iso if since_iso is not None else since.strftime("%Y-%m-%d")
            return s >= iso_cut
        if ":" not in s:
            bare = parse_day(s)
            if bare is not None:
                return bare >= since
    moment = parse_utc(raw)
    return moment is not None and moment >= since


def _matches_raw(raw, kind: str, spec: dict, valid_iso_cache: dict | None = None) -> bool:
    if kind == "text":
        text = str(raw if raw is not None else "").strip().casefold()
        contains = spec.get("_contains_cf")
        if contains is None and "contains" in spec:
            contains = str(spec["contains"]).strip().casefold()
        if contains is not None and contains not in text:
            return False
        values = spec.get("_values_cf")
        if values is None and "values" in spec:
            values = {s.casefold() for v in spec["values"] if (s := str(v).strip())}
        if values is not None and text not in values:
            return False
        return True
    if kind == "number":
        if isinstance(raw, bool):
            return False
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return False                                  # no value can't be inside a range
        if not math.isfinite(number):
            return False
        lo = spec.get("min")
        if lo is not None:
            if isinstance(lo, bool) or not math.isfinite(lo) or number < lo:
                return False
        hi = spec.get("max")
        if hi is not None:
            if isinstance(hi, bool) or not math.isfinite(hi) or number > hi:
                return False
        return True
    if kind == "date":
        since = spec["_since_dt"] if "_since_dt" in spec else parse_day(spec.get("since", ""))
        since_iso = spec.get("_since_iso")
        return _matches_date_raw(raw, since, since_iso, valid_iso_cache)
    return True


def matches(model, src_row: int, field: str, kind: str, spec: dict) -> bool:
    row = model.row_at(src_row)
    if row is None:
        return False
    return _matches_raw(model.filter_value(row, field), kind, spec)


def _field_extractor(model, field: str):
    """Fast callable(row) -> raw value for a StationModel, or None for generic models."""
    if not hasattr(model, "_rows") or not hasattr(model, "live_songs"):
        return None
    if field == "url" and getattr(model, "url_provider", None) is not None:
        return model.url_provider
    if field == "playing" and model.live_songs:
        live = model.live_songs
        return lambda row: live.get(row.get("url", "")) or row.get("playing", "")
    if field.startswith("x:"):
        xkey = field[2:]
        return lambda row: e.get(xkey, "") if isinstance(e := row.get("extra"), dict) else ""
    if field == "source":
        sp = getattr(model, "source_provider", None)
        if sp is not None:
            return lambda row: sp(row) or ""
        return lambda row: row.get("_source", "") or ""
    return lambda row: row.get(field, "")


def value_counts(model, field: str) -> list[tuple[str, int]]:
    """The distinct values of a text field among the loaded stations, most common first."""
    if hasattr(model, "_rows") and hasattr(model, "live_songs"):
        rows = model._rows
        if field.startswith("x:"):
            xkey = field[2:]
            counts = Counter(
                s for row in rows
                if isinstance(e := row.get("extra"), dict)
                and (v := e.get(xkey)) not in (None, "", 0)
                and (s := (v.strip() if type(v) is str else str(v).strip()))
            )
            return counts.most_common(MAX_PICK)
        if field not in ("url", "playing", "source"):
            counts = Counter(
                s for row in rows
                if (v := row.get(field)) not in (None, "", 0)
                and (s := (v.strip() if type(v) is str else str(v).strip()))
            )
            return counts.most_common(MAX_PICK)
        extract = _field_extractor(model, field)
        counts = Counter(
            s for row in rows
            if (v := extract(row)) not in (None, "", 0)
            and (s := (v.strip() if type(v) is str else str(v).strip()))
        )
        return counts.most_common(MAX_PICK)
    counts = Counter(
        s for r in range(model.rowCount())
        if (row := model.row_at(r)) is not None
        and (s := str(model.filter_value(row, field) or "").strip())
    )
    return counts.most_common(MAX_PICK)


def _coerce_sort_key(val):
    if val is None:
        return ""
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, float):
        return val if math.isfinite(val) else 0.0
    if isinstance(val, int):
        return val
    return str(val)


class StationProxy(QAbstractProxyModel):
    """Python-indexed sort/filter proxy for the station table: C-level Timsort, single-pass
    pure-Python filtering, incremental page insertion, and O(1) icon/live-song forwarding."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._source: QAbstractItemModel | None = None
        self._is_station_model: bool = False
        self._model_conns: list[tuple] = []
        self._order: list[int] = []
        self._reverse: list[int] = []
        self._sort_column: int = -1
        self._sort_order: Qt.SortOrder = Qt.AscendingOrder
        self._sort_role: int = Qt.DisplayRole
        self._sort_keys: list | None = None
        self._sort_keys_col: int = -1
        self._filter_mode: str = "fixed"             # "fixed" | "regex" | "wildcard"
        self._filter_pattern: str = ""
        self._filter_regex: QRegularExpression | None = None
        self._needle: str | None = ""                # fixed-string filter text (casefolded when applicable)
        self._filter_case: Qt.CaseSensitivity = Qt.CaseSensitive
        self._filter_key_column: int = 0
        self._filter_role: int = Qt.DisplayRole
        self._dynamic_sort_filter: bool = True
        self.field_filters: dict[str, dict] = {}
        self._kinds: dict[str, str] = {}
        self._compiled: dict[str, dict] = {}

    # ---- source binding ----
    def setSourceModel(self, model) -> None:
        if model is self._source:
            return
        self.beginResetModel()
        self._disconnect_source()
        super().setSourceModel(model)
        self._source = model
        self._is_station_model = isinstance(model, StationModel)
        self._drop_sort_keys()
        if model is not None:
            if self.field_filters:
                self._kinds = {f: field_kind(model, f) for f in self.field_filters}
                self._compiled = {f: compile_spec(self._kinds.get(f, "text"), s)
                                  for f, s in self.field_filters.items()}
            if self._sort_column >= model.columnCount():
                self._sort_column = -1
            self._connect_source(model)
        else:
            self._kinds = {}
            self._compiled = {}
        self._rebuild_mapping()
        self.endResetModel()

    def _connect_source(self, model) -> None:
        pairs = (
            (model.modelAboutToBeReset, self._on_source_about_to_be_reset),
            (model.modelReset, self._on_source_reset),
            (model.rowsInserted, self._on_source_rows_inserted),
            (model.rowsRemoved, self._on_source_rows_removed),
            (model.dataChanged, self._on_source_data_changed),
            (model.headerDataChanged, self._on_source_header_changed),
            (model.layoutChanged, self._on_source_layout_changed),
        )
        for sig, slot in pairs:
            sig.connect(slot)
        self._model_conns = list(pairs)

    def _disconnect_source(self) -> None:
        for sig, slot in self._model_conns:
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._model_conns.clear()

    def _drop_sort_keys(self, *_args) -> None:
        self._sort_keys = None
        self._sort_keys_col = -1

    # ---- QAbstractProxyModel API ----
    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if parent.isValid() or self._source is None:
            return QModelIndex()
        if 0 <= row < len(self._order) and 0 <= column < self._source.columnCount():
            return self.createIndex(row, column)
        return QModelIndex()

    def parent(self, child=None):
        if child is None:
            return super().parent()
        return QModelIndex()

    def sibling(self, row: int, column: int, idx: QModelIndex) -> QModelIndex:
        return self.index(row, column)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._order)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid() or self._source is None:
            return 0
        return self._source.columnCount()

    def hasChildren(self, parent: QModelIndex = QModelIndex()) -> bool:
        return False if parent.isValid() else bool(self._order)

    def mapToSource(self, proxyIndex: QModelIndex) -> QModelIndex:
        if not proxyIndex.isValid() or self._source is None:
            return QModelIndex()
        r = proxyIndex.row()
        if 0 <= r < len(self._order):
            return self._source.index(self._order[r], proxyIndex.column())
        return QModelIndex()

    def mapFromSource(self, sourceIndex: QModelIndex) -> QModelIndex:
        if not sourceIndex.isValid() or self._source is None or sourceIndex.model() is not self._source:
            return QModelIndex()
        sr = sourceIndex.row()
        if 0 <= sr < len(self._reverse):
            pr = self._reverse[sr]
            if pr >= 0:
                return self.createIndex(pr, sourceIndex.column())
        return QModelIndex()

    def data(self, proxyIndex: QModelIndex, role: int = Qt.DisplayRole):
        if not proxyIndex.isValid() or self._source is None:
            return None
        if self._is_station_model and role not in _HANDLED_ROLES:
            return None
        r = proxyIndex.row()
        if 0 <= r < len(self._order):
            return self._source.data(self._source.index(self._order[r], proxyIndex.column()), role)
        return None

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.DisplayRole):
        if self._source is None:
            return None
        if orientation == Qt.Vertical and role == Qt.DisplayRole and 0 <= section < len(self._order):
            return section + 1
        return self._source.headerData(section, orientation, role)

    def flags(self, index: QModelIndex) -> Qt.ItemFlags:
        if not index.isValid() or self._source is None:
            return Qt.NoItemFlags
        return self._source.flags(self.mapToSource(index))

    # ---- QSortFilterProxyModel compatibility settings ----
    def sortColumn(self) -> int:
        return self._sort_column

    def sortOrder(self) -> Qt.SortOrder:
        return self._sort_order

    def sortRole(self) -> int:
        return self._sort_role

    def setSortRole(self, role: int) -> None:
        if role != self._sort_role:
            self._sort_role = role
            self._drop_sort_keys()
            if self._sort_column >= 0 and self._source is not None:
                self._reorder_in_place()

    def filterRole(self) -> int:
        return self._filter_role

    def setFilterRole(self, role: int) -> None:
        if role != self._filter_role:
            self._filter_role = role
            if self._has_text_filter():
                self.invalidateFilter()

    def filterKeyColumn(self) -> int:
        return self._filter_key_column

    def setFilterKeyColumn(self, column: int) -> None:
        if column != self._filter_key_column:
            self._filter_key_column = column
            if self._has_text_filter():
                self.invalidateFilter()

    def filterCaseSensitivity(self) -> Qt.CaseSensitivity:
        return self._filter_case

    def setFilterCaseSensitivity(self, cs: Qt.CaseSensitivity) -> None:
        if cs != self._filter_case:
            self._filter_case = cs
            if self._filter_regex is not None:
                opts = self._filter_regex.patternOptions()
                if cs == Qt.CaseInsensitive:
                    opts |= QRegularExpression.CaseInsensitiveOption
                else:
                    opts &= ~QRegularExpression.CaseInsensitiveOption
                self._filter_regex.setPatternOptions(opts)
            if self._has_text_filter():
                self.invalidateFilter()

    def dynamicSortFilter(self) -> bool:
        return self._dynamic_sort_filter

    def setDynamicSortFilter(self, enable: bool) -> None:
        self._dynamic_sort_filter = bool(enable)

    def setFilterFixedString(self, pattern: str) -> None:
        text = str(pattern)
        folded = text.casefold()
        ci = self._filter_case == Qt.CaseInsensitive or (self._is_station_model and self._filter_key_column == 0)
        if self._filter_mode == "fixed" and (self._needle == folded if ci else self._filter_pattern == text):
            return
        self._filter_mode = "fixed"
        self._filter_pattern = text
        self._filter_regex = None
        self._needle = folded
        self.invalidateFilter()

    def setFilterRegularExpression(self, pattern) -> None:
        if isinstance(pattern, QRegularExpression):
            rx = QRegularExpression(pattern)
            raw = rx.pattern()
        else:
            raw = str(pattern)
            rx = QRegularExpression(raw)
        if self._filter_case == Qt.CaseInsensitive:
            rx.setPatternOptions(rx.patternOptions() | QRegularExpression.CaseInsensitiveOption)
        self._filter_mode = "regex"
        self._filter_pattern = raw
        self._filter_regex = rx
        self._needle = None
        self.invalidateFilter()

    def setFilterWildcard(self, pattern: str) -> None:
        raw = str(pattern)
        rx = QRegularExpression(QRegularExpression.wildcardToRegularExpression(raw))
        if self._filter_case == Qt.CaseInsensitive:
            rx.setPatternOptions(rx.patternOptions() | QRegularExpression.CaseInsensitiveOption)
        self._filter_mode = "wildcard"
        self._filter_pattern = raw
        self._filter_regex = rx
        self._needle = None
        self.invalidateFilter()

    def set_field_filters(self, filters: dict[str, dict]) -> None:
        model = self._source
        wanted = {f: s for f, s in filters.items() if s}
        kinds = {f: field_kind(model, f) for f in wanted} if model is not None else {}
        if wanted == self.field_filters and kinds == self._kinds:
            return
        self.field_filters, self._kinds = wanted, kinds
        self._compiled = {f: compile_spec(kinds.get(f, "text"), s) for f, s in wanted.items()}
        self.invalidateFilter()

    def invalidateFilter(self) -> None:
        self.beginResetModel()
        self._rebuild_mapping()
        self.endResetModel()

    def invalidate(self) -> None:
        self._drop_sort_keys()
        self.invalidateFilter()

    # ---- filtering ----
    def _has_text_filter(self) -> bool:
        if self._filter_mode == "fixed":
            return bool(self._needle)
        return bool(self._filter_pattern)

    def _filter_rows(self, source_indices) -> list[int]:
        model = self._source
        if model is None:
            return []
        has_text = self._has_text_filter()
        compiled = self._compiled
        if not has_text and not compiled:
            return list(source_indices)

        candidates = list(source_indices)
        if not candidates:
            return []

        if has_text:
            if self._filter_mode == "fixed":
                needle = self._needle
                if self._is_station_model and self._filter_key_column == 0:
                    search = model.ensure_search()
                    candidates = [r for r in candidates if needle in search[r]]
                else:
                    col = self._filter_key_column
                    role = self._filter_role
                    ci = self._filter_case == Qt.CaseInsensitive
                    pat = needle if ci else self._filter_pattern
                    if col < 0:
                        ncols = model.columnCount()
                        out = []
                        for r in candidates:
                            for c in range(ncols):
                                val = str(model.data(model.index(r, c), role) or "")
                                if pat in (val.casefold() if ci else val):
                                    out.append(r)
                                    break
                        candidates = out
                    else:
                        if ci:
                            candidates = [r for r in candidates
                                          if pat in str(model.data(model.index(r, col), role) or "").casefold()]
                        else:
                            candidates = [r for r in candidates
                                          if pat in str(model.data(model.index(r, col), role) or "")]
            else:
                rx = self._filter_regex
                if rx is not None and rx.isValid():
                    col = self._filter_key_column
                    role = self._filter_role
                    match_fn = rx.match
                    if self._is_station_model and col == 0 and role == FILTER_ROLE:
                        search = model.ensure_search()
                        candidates = [r for r in candidates if match_fn(search[r]).hasMatch()]
                    elif col < 0:
                        ncols = model.columnCount()
                        out = []
                        for r in candidates:
                            for c in range(ncols):
                                if match_fn(str(model.data(model.index(r, c), role) or "")).hasMatch():
                                    out.append(r)
                                    break
                        candidates = out
                    else:
                        candidates = [r for r in candidates
                                      if match_fn(str(model.data(model.index(r, col), role) or "")).hasMatch()]

        if not candidates or not compiled:
            return candidates

        rows = model._rows if self._is_station_model else None
        for field, spec in compiled.items():
            kind = self._kinds.get(field, "text")
            if rows is not None:
                extract = _field_extractor(model, field)
                if kind == "text":
                    contains = spec.get("_contains_cf")
                    values = spec.get("_values_cf")
                    if contains is not None and values is not None:
                        candidates = [
                            r for r in candidates
                            if (t := str(v if (v := extract(rows[r])) is not None else "").strip().casefold()) in values
                            and contains in t
                        ]
                    elif contains is not None:
                        candidates = [
                            r for r in candidates
                            if contains in str(v if (v := extract(rows[r])) is not None else "").strip().casefold()
                        ]
                    elif values is not None:
                        candidates = [
                            r for r in candidates
                            if str(v if (v := extract(rows[r])) is not None else "").strip().casefold() in values
                        ]
                elif kind == "number":
                    lo = spec.get("min")
                    hi = spec.get("max")
                    isfinite = math.isfinite
                    out = []
                    for r in candidates:
                        raw = extract(rows[r])
                        if isinstance(raw, bool):
                            continue
                        try:
                            num = float(raw)
                        except (TypeError, ValueError):
                            continue
                        if not isfinite(num):
                            continue
                        if lo is not None and (isinstance(lo, bool) or not isfinite(lo) or num < lo):
                            continue
                        if hi is not None and (isinstance(hi, bool) or not isfinite(hi) or num > hi):
                            continue
                        out.append(r)
                    candidates = out
                elif kind == "date":
                    since = spec.get("_since_dt")
                    since_iso = spec.get("_since_iso")
                    iso_cache: dict[str, bool] = {}
                    candidates = [r for r in candidates
                                  if _matches_date_raw(extract(rows[r]), since, since_iso, iso_cache)]
            else:
                iso_cache = {}
                candidates = [r for r in candidates
                              if _matches_raw(model.filter_value(model.row_at(r), field), kind, spec, iso_cache)]
            if not candidates:
                break
        return candidates

    def filterAcceptsRow(self, row: int, parent=QModelIndex()) -> bool:
        if self._source is None or not (0 <= row < self._source.rowCount()):
            return False
        return bool(self._filter_rows((row,)))

    # ---- sorting ----
    def _get_sort_keys(self, column: int) -> list | None:
        model = self._source
        if model is None or column < 0 or column >= model.columnCount():
            return None
        n = model.rowCount()
        if self._sort_keys is not None and self._sort_keys_col == column and len(self._sort_keys) == n:
            return self._sort_keys
        if self._is_station_model and self._sort_role == SORT_ROLE:
            keys = model.sort_keys(column)
        else:
            role = self._sort_role
            keys = [_coerce_sort_key(model.data(model.index(r, column), role)) for r in range(n)]
        self._sort_keys = keys
        self._sort_keys_col = column
        return keys

    def _sort_order_list(self, order: list[int]) -> None:
        if self._sort_column < 0 or len(order) <= 1:
            return
        keys = self._get_sort_keys(self._sort_column)
        if keys is None:
            return
        desc = self._sort_order == Qt.DescendingOrder
        try:
            order.sort(key=keys.__getitem__, reverse=desc)
        except TypeError:
            order.sort(key=lambda r: str(keys[r]), reverse=desc)

    def _rebuild_reverse(self) -> None:
        n = self._source.rowCount() if self._source is not None else 0
        rev = [-1] * n
        for pr, sr in enumerate(self._order):
            rev[sr] = pr
        self._reverse = rev

    def _rebuild_mapping(self) -> None:
        model = self._source
        if model is None:
            self._order = []
            self._reverse = []
            return
        n = model.rowCount()
        order = self._filter_rows(range(n))
        if self._sort_column >= 0:
            self._sort_order_list(order)
        self._order = order
        self._rebuild_reverse()

    def _reorder_in_place(self) -> None:
        if not self._order:
            return
        self.layoutAboutToBeChanged.emit()
        old_persistent = self.persistentIndexList()
        mapped = [
            (self._order[idx.row()], idx.column()) if 0 <= idx.row() < len(self._order) else (-1, idx.column())
            for idx in old_persistent
        ]
        if self._sort_column < 0:
            self._order.sort()
        else:
            self._sort_order_list(self._order)
        self._rebuild_reverse()
        if old_persistent:
            rev = self._reverse
            nrev = len(rev)
            new_persistent = [
                self.createIndex(rev[sr], col) if 0 <= sr < nrev and rev[sr] >= 0 else QModelIndex()
                for sr, col in mapped
            ]
            self.changePersistentIndexList(old_persistent, new_persistent)
        self.layoutChanged.emit()

    def sort(self, column: int, order: Qt.SortOrder = Qt.AscendingOrder) -> None:
        if column == self._sort_column and (column < 0 or order == self._sort_order):
            return
        self._sort_column = column
        self._sort_order = order
        if column < 0:
            self._drop_sort_keys()
        if self._source is None:
            return
        self._reorder_in_place()

    # ---- source model signal handlers ----
    def _on_source_about_to_be_reset(self) -> None:
        self.beginResetModel()

    def _on_source_reset(self) -> None:
        self._drop_sort_keys()
        model = self._source
        if model is not None:
            if self._sort_column >= model.columnCount():
                self._sort_column = -1
            if self.field_filters:
                kinds = {f: field_kind(model, f) for f in self.field_filters}
                if kinds != self._kinds:
                    self._kinds = kinds
                    self._compiled = {f: compile_spec(kinds.get(f, "text"), s)
                                      for f, s in self.field_filters.items()}
        self._rebuild_mapping()
        self.endResetModel()

    def _on_source_rows_inserted(self, parent: QModelIndex, first: int, last: int) -> None:
        if parent.isValid() or self._source is None:
            return
        model = self._source
        added = last - first + 1
        if added <= 0:
            return
        old_n = len(self._reverse)
        if first != old_n:
            self._drop_sort_keys()
            self.invalidateFilter()
            return
        self._reverse.extend([-1] * added)
        if self._sort_keys is not None and self._sort_keys_col == self._sort_column and self._sort_column >= 0:
            if self._is_station_model and self._sort_role == SORT_ROLE:
                self._sort_keys.extend(model.sort_keys(self._sort_column, model._rows[first:last + 1]))
            else:
                role = self._sort_role
                col = self._sort_column
                self._sort_keys.extend(
                    _coerce_sort_key(model.data(model.index(r, col), role)) for r in range(first, last + 1)
                )
        matched = self._filter_rows(range(first, last + 1))
        if not matched:
            return
        if self._sort_column < 0 or not self._dynamic_sort_filter:
            start = len(self._order)
            self.beginInsertRows(QModelIndex(), start, start + len(matched) - 1)
            self._order.extend(matched)
            rev = self._reverse
            for offset, sr in enumerate(matched, start):
                rev[sr] = offset
            self.endInsertRows()
            return
        self._sort_order_list(matched)
        start = len(self._order)
        self.beginInsertRows(QModelIndex(), start, start + len(matched) - 1)
        self._order.extend(matched)
        rev = self._reverse
        for offset, sr in enumerate(matched, start):
            rev[sr] = offset
        self.endInsertRows()
        if start > 0:
            # Timsort merges two sorted runs ([existing] + [matched]) in O(N) C time,
            # keeping existing rows ahead of new rows on equal keys.
            self._reorder_in_place()

    def _on_source_rows_removed(self, parent: QModelIndex, first: int, last: int) -> None:
        if parent.isValid():
            return
        self._drop_sort_keys()
        self.invalidateFilter()

    def _on_source_layout_changed(self, *_args) -> None:
        self._drop_sort_keys()
        self.invalidateFilter()

    def _on_source_header_changed(self, orientation, first: int, last: int) -> None:
        self.headerDataChanged.emit(orientation, first, last)

    def _emit_mapped_data_changed(self, r1: int, r2: int, c1: int, c2: int, roles: list) -> None:
        if not self._order:
            return
        rev = self._reverse
        nrev = len(rev)
        if r1 == r2:
            if 0 <= r1 < nrev:
                pr = rev[r1]
                if pr >= 0:
                    self.dataChanged.emit(self.createIndex(pr, c1), self.createIndex(pr, c2), roles)
            return
        if r1 <= 0 and r2 >= nrev - 1:
            self.dataChanged.emit(self.createIndex(0, c1), self.createIndex(len(self._order) - 1, c2), roles)
            return
        prs = sorted(pr for sr in range(max(0, r1), min(nrev, r2 + 1)) if (pr := rev[sr]) >= 0)
        if not prs:
            return
        if len(prs) >= 400:
            self.dataChanged.emit(self.createIndex(0, c1), self.createIndex(len(self._order) - 1, c2), roles)
            return
        start = prev = prs[0]
        for pr in prs[1:]:
            if pr != prev + 1:
                self.dataChanged.emit(self.createIndex(start, c1), self.createIndex(prev, c2), roles)
                start = pr
            prev = pr
        self.dataChanged.emit(self.createIndex(start, c1), self.createIndex(prev, c2), roles)

    def _on_source_data_changed(self, topLeft: QModelIndex, bottomRight: QModelIndex, roles=()) -> None:
        model = self._source
        if model is None or not topLeft.isValid() or not bottomRight.isValid():
            return
        r1, r2 = topLeft.row(), bottomRight.row()
        c1, c2 = topLeft.column(), bottomRight.column()
        role_list = list(roles) if roles else []
        role_set = set(role_list)

        affects_sort = (
            self._sort_column >= 0
            and c1 <= self._sort_column <= c2
            and (not role_set or self._sort_role in role_set)
        )
        if self._is_station_model and self._filter_key_column == 0 and self._filter_mode == "fixed":
            affects_text = self._has_text_filter() and (not role_set or FILTER_ROLE in role_set)
        else:
            affects_text = (
                self._has_text_filter()
                and (not role_set or self._filter_role in role_set)
                and (self._filter_key_column < 0 or c1 <= self._filter_key_column <= c2)
            )
        affects_field = False
        if self._compiled and (not role_set or Qt.DisplayRole in role_set
                               or SORT_ROLE in role_set or FILTER_ROLE in role_set):
            if self._is_station_model:
                cols = model._cols
                for col in range(max(0, c1), min(len(cols), c2 + 1)):
                    if cols[col][1] in self._compiled:
                        affects_field = True
                        break
            else:
                affects_field = True

        if not affects_sort and not affects_text and not affects_field:
            self._emit_mapped_data_changed(r1, r2, c1, c2, role_list)
            return

        span = r2 - r1 + 1
        if affects_sort and self._sort_keys is not None and self._sort_keys_col == self._sort_column:
            if span <= 256 and len(self._sort_keys) == model.rowCount():
                if self._is_station_model and self._sort_role == SORT_ROLE:
                    key_name = model._cols[self._sort_column][1]
                    for sr in range(r1, r2 + 1):
                        self._sort_keys[sr] = model.sort_value(model._rows[sr], key_name)
                else:
                    role = self._sort_role
                    col = self._sort_column
                    for sr in range(r1, r2 + 1):
                        self._sort_keys[sr] = _coerce_sort_key(model.data(model.index(sr, col), role))
            else:
                self._drop_sort_keys()

        if affects_text or affects_field:
            if span <= 256:
                rev = self._reverse
                accepted = set(self._filter_rows(range(r1, r2 + 1)))
                membership_changed = any((sr in accepted) != (rev[sr] >= 0) for sr in range(r1, r2 + 1)
                                         if 0 <= sr < len(rev))
                if membership_changed:
                    self.invalidateFilter()
                    return
            else:
                self.invalidateFilter()
                return

        if affects_sort and self._dynamic_sort_filter:
            self._reorder_in_place()
        self._emit_mapped_data_changed(r1, r2, c1, c2, role_list)
