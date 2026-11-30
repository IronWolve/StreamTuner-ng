"""Station table model — a proper QAbstractTableModel so the view virtualizes
big lists (Qt's strength; DECISIONS D2). Sorting/filtering via a proxy in the view.
"""

from __future__ import annotations

import itertools
import math

from ..security import display_url, station_rows
from ..timefmt import local_stamp

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt

# custom role the sort-proxy uses so numbers sort as numbers (not as strings)
SORT_ROLE = Qt.UserRole + 1
# custom role the filter uses so search matches name + genre + country + now-playing
FILTER_ROLE = Qt.UserRole + 2
_NUMERIC = frozenset({"bitrate", "votes", "listeners"})
_HANDLED_ROLES = frozenset((Qt.DisplayRole, Qt.DecorationRole, SORT_ROLE, FILTER_ROLE, Qt.TextAlignmentRole))

COLUMNS = [
    ("Station", "title"),
    ("Genre", "genre"),
    ("Bitrate", "bitrate"),
    ("Codec", "format"),
    ("Listeners", "listeners"),
    ("Votes", "votes"),
    ("Country", "country"),
    ("Description", "description"),
    ("Now Playing", "playing"),
    ("URL", "url"),
    ("Website", "homepage"),
    ("Playlist", "listformat"),
    ("Source", "source"),
]
_SCANNABLE_BUILTIN_KEYS = tuple(key for _label, key in COLUMNS if key not in ("title", "source"))
_PLAYING_COL = next(i for i, (_lbl, key) in enumerate(COLUMNS) if key == "playing")
_URL_COL = next(i for i, (_lbl, key) in enumerate(COLUMNS) if key == "url")
# Fields that stay off until the user turns them on (right-click the table or View > Columns):
# the stream URL is long, the playlist type is technical, and the source service only helps in
# lists that mix services (Favorites, Local, search results).
DEFAULT_HIDDEN = frozenset({"url", "listformat", "source"})
DEFAULT_WIDTH = 110
DEFAULT_WIDTHS = {"title": 230, "genre": 100, "bitrate": 60, "format": 60, "listeners": 80, "votes": 65,
                  "country": 95, "description": 200, "playing": 200, "url": 320, "homepage": 220,
                  "listformat": 70, "source": 120}


class StationModel(QAbstractTableModel):
    def __init__(self):
        super().__init__()
        self._rows: list[dict] = []
        self._positions: dict[str, int] = {}
        self._favicon_rows: dict[str, list[int]] | None = None
        self._search_cache: list[str] | None = None
        self._populated: set[str] = set()
        self._extra: list[tuple[str, str, str]] = []     # declared (label, key, type) of the viewed channel
        self._cols = list(COLUMNS)                       # built-in columns + "x:<key>" extras
        self.live_songs: dict[str, str] = {}
        self._types: dict[str, str] = {}                 # "x:<key>" -> text|int|float|date
        self.icon_provider = None    # callable(row) -> QIcon | None  (station favicon)
        self.fav_provider = None     # callable(url) -> bool          (is favourited)
        self.source_provider = None  # callable(row) -> str           (service the row belongs to)
        self.url_provider = None     # credential-free public address, separate from stored routing IDs

    ICON_ROLES = [Qt.DecorationRole, Qt.DisplayRole]
    ICON_ONLY_ROLES = [Qt.DecorationRole]
    FAV_ROLES = [Qt.DisplayRole]
    ICON_FULL_AT = 400          # this many changed rows: announce the whole column, it is as cheap

    @property
    def _search(self) -> list[str]:
        return self.ensure_search()

    @_search.setter
    def _search(self, value: list[str] | None) -> None:
        self._search_cache = value

    def _ensure_favicon_index(self) -> dict[str, list[int]]:
        idx = self._favicon_rows
        if idx is None:
            idx = {}
            for i, row in enumerate(self._rows):
                fav = row.get("favicon")
                if fav:
                    bucket = idx.get(fav)
                    if bucket is None:
                        idx[fav] = [i]
                    else:
                        bucket.append(i)
            self._favicon_rows = idx
        return idx

    def refresh_icons(self, keys=None, *, roles=None) -> None:
        """Repaint station icons. With ``keys`` (favicon addresses and station URLs whose icon just arrived) only
        the rows that use them are announced."""
        if not self._rows:
            return
        emit_roles = self.ICON_ROLES if roles is None else list(roles)
        if keys is None:
            self._emit_icon_rows(0, len(self._rows) - 1, emit_roles)
            return
        keys = set(keys)
        if not keys:
            return
        positions = self._positions
        hits: set[int] = set()
        unmatched: list = []
        fav_idx = self._favicon_rows
        for key in keys:
            pos = positions.get(key)
            if pos is not None:
                hits.add(pos)
                if fav_idx is not None:
                    bucket = fav_idx.get(key)
                    if bucket:
                        hits.update(bucket)
            else:
                unmatched.append(key)
        if unmatched:
            fav_idx = self._ensure_favicon_index()
            for key in unmatched:
                bucket = fav_idx.get(key)
                if bucket:
                    hits.update(bucket)
        if not hits:
            return
        if len(hits) >= self.ICON_FULL_AT:
            self._emit_icon_rows(0, len(self._rows) - 1, emit_roles)
            return
        changed = sorted(hits)
        start = previous = changed[0]
        for i in changed[1:]:
            if i != previous + 1:
                self._emit_icon_rows(start, previous, emit_roles)
                start = i
            previous = i
        self._emit_icon_rows(start, previous, emit_roles)

    def refresh_favourite(self, url: str) -> None:
        """Repaint only the favourite star display text of one station row."""
        if not url:
            return
        pos = self._positions.get(url)
        if pos is not None:
            idx = self.index(pos, 0)
            self.dataChanged.emit(idx, idx, self.FAV_ROLES)

    def _emit_icon_rows(self, first: int, last: int, roles=None) -> None:
        self.dataChanged.emit(self.index(first, 0), self.index(last, 0),
                              self.ICON_ROLES if roles is None else roles)

    @staticmethod
    def _search_text(row: dict, live_song: str = "") -> str:
        get = row.get
        playing = live_song or get("playing", "")
        base = (
            f"{get('title', '')} {get('genre', '')} {get('country', '')} "
            f"{get('description', '')} {playing}"
        )
        extra = get("extra")
        if extra:
            tail = " ".join(v for v in extra.values() if isinstance(v, str))
            if tail:
                base = base + " " + tail
        return base.casefold()

    def ensure_search(self) -> list[str]:
        """Materialize the lower-cased search haystack per row on first quick-filter use."""
        cache = self._search_cache
        if cache is None:
            live = self.live_songs
            fn = self._search_text
            if live:
                cache = [fn(row, live.get(row.get("url", ""), "")) for row in self._rows]
            else:
                cache = [fn(row) for row in self._rows]
            self._search_cache = cache
        return cache

    def columns(self) -> list[tuple[str, str]]:
        """[(label, field)] for the viewed channel: built-ins, then its declared extras (`x:<key>`)."""
        return list(self._cols)

    def column_type(self, field: str) -> str | None:
        return self._types.get(field)

    def set_extra_columns(self, spec) -> bool:
        """Show a channel's declared extra columns. Returns True when the column set changed."""
        spec = [tuple(item) for item in spec or ()]
        if spec == self._extra:
            return False
        self.beginResetModel()
        self._extra = spec
        self._cols = list(COLUMNS) + [(label, "x:" + key) for label, key, _kind in spec]
        self._types = {"x:" + key: kind for _label, key, kind in spec}
        self._populated.clear()
        self._scan_populated(self._rows)
        self.endResetModel()
        return True

    def _scan_populated(self, rows: list[dict]) -> None:
        """Record which columns have at least one non-empty value, stopping as soon as all are seen."""
        if not rows:
            return
        populated = self._populated
        missing_builtin = [k for k in _SCANNABLE_BUILTIN_KEYS if k not in populated]
        missing_extra = [(k[2:], k) for k in self._types if k not in populated]
        live = self.live_songs
        check_live = bool(live) and "playing" not in populated
        if not missing_builtin and not missing_extra and not check_live:
            return
        for row in rows:
            if check_live and live.get(row.get("url", "")):
                populated.add("playing")
                if "playing" in missing_builtin:
                    missing_builtin.remove("playing")
                check_live = False
            if missing_builtin:
                found = None
                for k in missing_builtin:
                    if row.get(k) not in (None, "", 0):
                        populated.add(k)
                        if found is None:
                            found = [k]
                        else:
                            found.append(k)
                if found is not None:
                    for k in found:
                        missing_builtin.remove(k)
                    if "playing" in found:
                        check_live = False
            if missing_extra:
                extra = row.get("extra")
                if isinstance(extra, dict) and extra:
                    found_x = None
                    for pair in missing_extra:
                        if extra.get(pair[0]) not in (None, "", 0):
                            populated.add(pair[1])
                            if found_x is None:
                                found_x = [pair]
                            else:
                                found_x.append(pair)
                    if found_x is not None:
                        for pair in found_x:
                            missing_extra.remove(pair)
            if not missing_builtin and not missing_extra and not check_live:
                break

    def sort_value(self, row, key):
        """The raw, comparable value a column sorts by, so numbers sort numerically."""
        kind = self._types.get(key)
        val = self._value(row, key)
        if kind in ("int", "float"):
            if isinstance(val, bool):
                return 0.0
            try:
                num = float(val or 0)
            except (TypeError, ValueError):
                return 0.0
            return num if math.isfinite(num) else 0.0
        if key in _NUMERIC:
            if isinstance(val, bool):
                return 0
            try:
                if isinstance(val, float) and not math.isfinite(val):
                    return 0
                return int(val or 0)
            except (TypeError, ValueError, OverflowError):
                return 0
        return ("" if val is None else str(val)).lower()

    def sort_keys(self, column: int, rows: list[dict] | None = None) -> list:
        """The sort value of every row (or a supplied batch) for one column, worked out once for a whole sort."""
        target = self._rows if rows is None else rows
        if not target:
            return []
        key = self._cols[column][1]
        kind = self._types.get(key)
        isfinite = math.isfinite
        if kind in ("int", "float"):
            xkey = key[2:]
            out = []
            for row in target:
                extra = row.get("extra")
                val = extra.get(xkey, "") if isinstance(extra, dict) else ""
                if isinstance(val, bool):
                    out.append(0.0)
                else:
                    try:
                        num = float(val or 0)
                    except (TypeError, ValueError):
                        num = 0.0
                    out.append(num if isfinite(num) else 0.0)
            return out
        if key in _NUMERIC:
            out = []
            for row in target:
                val = row.get(key, 0)
                if type(val) is int:
                    out.append(val)
                elif isinstance(val, bool):
                    out.append(0)
                else:
                    try:
                        if isinstance(val, float) and not isfinite(val):
                            out.append(0)
                        else:
                            out.append(int(val or 0))
                    except (TypeError, ValueError, OverflowError):
                        out.append(0)
            return out
        if key.startswith("x:"):
            xkey = key[2:]
            return [
                ("" if (v := (e.get(xkey, "") if isinstance(e := row.get("extra"), dict) else "")) is None else str(v)).lower()
                for row in target
            ]
        if key == "url" and self.url_provider is not None:
            fn = self.url_provider
            return [("" if (v := fn(row)) is None else str(v)).lower() for row in target]
        if key == "playing" and self.live_songs:
            live = self.live_songs
            return [("" if (v := (live.get(row.get("url", "")) or row.get("playing", ""))) is None else str(v)).lower()
                    for row in target]
        if key == "source":
            fn = self.source_provider
            if fn is not None:
                return [str(fn(row) or "").lower() for row in target]
            return [str(row.get("_source", "") or "").lower() for row in target]
        return [("" if (v := row.get(key, "")) is None else str(v)).lower() for row in target]

    def filter_value(self, row, field):
        """The raw value a per-field filter compares (the favourite star and thousands commas never count)."""
        return self._value(row, field)

    def _emit_playing_rows(self, positions: list[int]) -> None:
        if not positions:
            return
        roles = [Qt.DisplayRole, SORT_ROLE, FILTER_ROLE]
        if len(positions) >= self.ICON_FULL_AT:
            self.dataChanged.emit(self.index(0, _PLAYING_COL), self.index(len(self._rows) - 1, _PLAYING_COL), roles)
            return
        start = previous = positions[0]
        for i in positions[1:]:
            if i != previous + 1:
                self.dataChanged.emit(self.index(start, _PLAYING_COL), self.index(previous, _PLAYING_COL), roles)
                start = i
            previous = i
        self.dataChanged.emit(self.index(start, _PLAYING_COL), self.index(previous, _PLAYING_COL), roles)

    def set_live_songs(self, songs: dict) -> None:
        """Songs stations announce right now (asked from their streams); shown in the Playing column while
        the app runs and never saved with the rows."""
        old = self.live_songs
        new = dict(list(songs.items())[-2000:])
        self.live_songs = new
        if not self._rows:
            return
        positions = self._positions
        diff_urls = {u for u in old.keys() | new.keys() if old.get(u, "") != new.get(u, "")}
        changed = sorted(positions[u] for u in diff_urls if u in positions)
        if not changed:
            return
        if any(new.get(self._rows[pos]["url"]) for pos in changed):
            self._populated.add("playing")
        cache = self._search_cache
        if cache is not None:
            fn = self._search_text
            rows = self._rows
            for pos in changed:
                row = rows[pos]
                cache[pos] = fn(row, new.get(row["url"], ""))
        self._emit_playing_rows(changed)

    def set_live_song(self, url: str, text: str) -> None:
        """Update (or clear with empty text) one station's live announced song in O(1)."""
        if not url:
            return
        text = str(text or "")
        old = self.live_songs.get(url, "")
        if text:
            if old == text:
                return
            self.live_songs[url] = text
            if len(self.live_songs) > 2000:
                excess = len(self.live_songs) - 2000
                for drop in list(self.live_songs)[:excess]:
                    self.live_songs.pop(drop, None)
        else:
            if url not in self.live_songs:
                return
            self.live_songs.pop(url, None)
        pos = self._positions.get(url)
        if pos is None:
            return
        if text:
            self._populated.add("playing")
        if self._search_cache is not None:
            self._search_cache[pos] = self._search_text(self._rows[pos], text)
        idx = self.index(pos, _PLAYING_COL)
        self.dataChanged.emit(idx, idx, [Qt.DisplayRole, SORT_ROLE, FILTER_ROLE])

    def _value(self, row, key):
        if key == "url" and self.url_provider is not None:
            return self.url_provider(row)
        if key == "playing" and self.live_songs:
            return self.live_songs.get(row.get("url", "")) or row.get("playing", "")
        if key.startswith("x:"):
            extra = row.get("extra")
            return extra.get(key[2:], "") if isinstance(extra, dict) else ""
        if key == "source":
            return (self.source_provider(row) if self.source_provider else row.get("_source", "")) or ""
        return row.get(key, "")

    def refresh_url(self, url: str) -> None:
        position = self._positions.get(url)
        if position is not None:
            index = self.index(position, _URL_COL)
            self.dataChanged.emit(index, index, [Qt.DisplayRole, SORT_ROLE, FILTER_ROLE])

    def _display(self, row, key) -> str:
        """The text a cell shows (also what the clipped-cell tooltip uses)."""
        val = self._value(row, key)
        kind = self._types.get(key)
        if kind:
            if val is None or val == "":
                return ""
            if kind == "int":
                return f"{val:,}" if isinstance(val, int) and not isinstance(val, bool) else str(val)
            if kind == "float":
                return f"{val:g}" if isinstance(val, (int, float)) and not isinstance(val, bool) else str(val)
            if kind == "date":
                return local_stamp(val)              # stored as UTC text; drawn in the computer's own time
            return str(val)
        if key in ("url", "homepage"):
            return display_url(val)
        if key == "title":
            title = "" if val is None else str(val)
            if self.fav_provider and self.fav_provider(row.get("url", "")):
                return "★ " + title       # mark favourites (visible in History too)
            return title
        if key == "bitrate":
            return f"{val}k" if val else ""
        if key in ("votes", "listeners"):
            return f"{val:,}" if val else ""
        if key == "format":
            return (val or "").replace("audio/", "")
        if key == "listformat":
            return str(val or "").upper()
        return "" if val is None else str(val)

    def find_text(self, src_row: int, field: str) -> str:
        """Lower-cased text of one cell for type-ahead: no favourite star, no thousands commas."""
        row = self._rows[src_row]
        if field == "title":
            val = row.get("title", "")
            return ("" if val is None else str(val)).casefold()
        val = self._value(row, field)
        kind = self._types.get(field)
        if kind:
            if val is None or val == "":
                return ""
            if kind == "int":
                return str(val).casefold()
            if kind == "float":
                return (f"{val:g}" if isinstance(val, (int, float)) and not isinstance(val, bool) else str(val)).casefold()
            if kind == "date":
                return local_stamp(val).casefold()
            return str(val).casefold()
        if field == "bitrate":
            return f"{val}k" if val else ""
        if field in ("votes", "listeners"):
            return str(val) if val else ""
        if field == "format":
            return (val or "").replace("audio/", "").casefold()
        if field == "listformat":
            return str(val or "").casefold()
        if field in ("url", "homepage"):
            return display_url(val).casefold()
        return ("" if val is None else str(val)).casefold()

    def find_prefix_row(self, src_rows, field: str, needle: str, *, start: int = 0) -> int | None:
        """Return the position in ``src_rows`` (starting at ``start``, wrapping once) whose ``field``
        starts with ``needle``, reading raw fields directly with zero favourite-provider calls."""
        count = len(src_rows)
        if not count:
            return None
        needle = needle.casefold()
        nlen = len(needle)
        start = start % count if start else 0
        if not nlen:
            return start
        rows = self._rows
        positions = itertools.chain(range(start, count), range(0, start))
        if field == "title":
            for pos in positions:
                val = rows[src_rows[pos]].get("title", "")
                if val and (val if type(val) is str else str(val))[:nlen].casefold().startswith(needle):
                    return pos
            return None
        if field == "bitrate":
            for pos in positions:
                val = rows[src_rows[pos]].get("bitrate")
                if val and f"{val}k".startswith(needle):
                    return pos
            return None
        if field in ("votes", "listeners"):
            for pos in positions:
                val = rows[src_rows[pos]].get(field)
                if val and str(val).startswith(needle):
                    return pos
            return None
        if field == "format":
            for pos in positions:
                val = rows[src_rows[pos]].get("format") or ""
                if val and val.replace("audio/", "")[:nlen].casefold().startswith(needle):
                    return pos
            return None
        if field == "listformat":
            for pos in positions:
                val = rows[src_rows[pos]].get("listformat")
                if val and str(val)[:nlen].casefold().startswith(needle):
                    return pos
            return None
        if field == "playing":
            live = self.live_songs
            if live:
                for pos in positions:
                    row = rows[src_rows[pos]]
                    val = live.get(row.get("url", "")) or row.get("playing", "")
                    if val and str(val)[:nlen].casefold().startswith(needle):
                        return pos
            else:
                for pos in positions:
                    val = rows[src_rows[pos]].get("playing", "")
                    if val and str(val)[:nlen].casefold().startswith(needle):
                        return pos
            return None
        if field == "source":
            sp = self.source_provider
            if sp is not None:
                for pos in positions:
                    val = sp(rows[src_rows[pos]]) or ""
                    if val and str(val)[:nlen].casefold().startswith(needle):
                        return pos
            else:
                for pos in positions:
                    val = rows[src_rows[pos]].get("_source", "") or ""
                    if val and str(val)[:nlen].casefold().startswith(needle):
                        return pos
            return None
        if field in ("url", "homepage"):
            up = self.url_provider if field == "url" else None
            if up is not None:
                for pos in positions:
                    val = display_url(up(rows[src_rows[pos]]))
                    if val and val[:nlen].casefold().startswith(needle):
                        return pos
            else:
                for pos in positions:
                    val = display_url(rows[src_rows[pos]].get(field, ""))
                    if val and val[:nlen].casefold().startswith(needle):
                        return pos
            return None
        if field.startswith("x:"):
            xkey = field[2:]
            kind = self._types.get(field)
            if kind == "date":
                for pos in positions:
                    extra = rows[src_rows[pos]].get("extra")
                    val = extra.get(xkey) if isinstance(extra, dict) else None
                    if val not in (None, ""):
                        text = local_stamp(val)
                        if text and text[:nlen].casefold().startswith(needle):
                            return pos
                return None
            if kind == "float":
                for pos in positions:
                    extra = rows[src_rows[pos]].get("extra")
                    val = extra.get(xkey) if isinstance(extra, dict) else None
                    if val not in (None, ""):
                        text = f"{val:g}" if isinstance(val, (int, float)) and not isinstance(val, bool) else str(val)
                        if text and text[:nlen].casefold().startswith(needle):
                            return pos
                return None
            for pos in positions:
                extra = rows[src_rows[pos]].get("extra")
                val = extra.get(xkey) if isinstance(extra, dict) else None
                if val not in (None, ""):
                    text = val if type(val) is str else str(val)
                    if text and text[:nlen].casefold().startswith(needle):
                        return pos
            return None
        # Built-in plain text fields (genre, country, description)
        for pos in positions:
            val = rows[src_rows[pos]].get(field, "")
            if val and (val if type(val) is str else str(val))[:nlen].casefold().startswith(needle):
                return pos
        return None

    def has_field(self, field):
        return field in ("title", "source") or field in self._populated

    def contains_url(self, url):
        return url in self._positions

    def set_rows(self, rows: list[dict], *, validated=False) -> None:
        src = rows if validated else station_rows(rows)
        positions: dict[str, int] = {}
        deduped: list[dict] = []
        for row in src:
            url = row["url"]
            if url not in positions:               # a station listed again (under another genre) shows once, at its first place
                positions[url] = len(deduped)
                deduped.append(row)
        self.beginResetModel()
        self._rows = deduped
        self._positions = positions
        self._favicon_rows = None
        self._search_cache = None
        self._populated.clear()
        self._scan_populated(deduped)
        self.endResetModel()

    def append_rows(self, rows: list[dict], *, validated=False) -> None:
        """Insert only unseen rows; indexes grow with the new page, not the whole catalog."""
        src = rows if validated else station_rows(rows)
        positions = self._positions
        new: list[dict] = []
        seen: set[str] = set()
        for row in src:
            url = row["url"]
            if url not in positions and url not in seen:
                new.append(row)
                seen.add(url)
        if not new:
            return
        start = len(self._rows)
        self.beginInsertRows(QModelIndex(), start, start + len(new) - 1)
        self._rows.extend(new)
        for i, row in enumerate(new, start):
            positions[row["url"]] = i
        if self._favicon_rows is not None:
            fav_idx = self._favicon_rows
            for i, row in enumerate(new, start):
                fav = row.get("favicon")
                if fav:
                    bucket = fav_idx.get(fav)
                    if bucket is None:
                        fav_idx[fav] = [i]
                    else:
                        bucket.append(i)
        if self._search_cache is not None:
            live = self.live_songs
            fn = self._search_text
            if live:
                self._search_cache.extend(fn(row, live.get(row.get("url", ""), "")) for row in new)
            else:
                self._search_cache.extend(fn(row) for row in new)
        self._scan_populated(new)
        self.endInsertRows()

    def rows(self) -> list[dict]:
        return list(self._rows)

    def set_playing(self, url: str, text: str) -> None:
        """Update the live 'Now Playing' for the row currently streaming, so the table
        matches the player bar's ICY metadata."""
        if not url:
            return
        i = self._positions.get(url)
        if i is None:
            return
        text = str(text or "")
        row = dict(self._rows[i])
        row["playing"] = text
        self._rows[i] = row
        if url in self.live_songs:
            if text:
                self.live_songs[url] = text
            else:
                self.live_songs.pop(url, None)
        if self._search_cache is not None:
            self._search_cache[i] = self._search_text(row, self.live_songs.get(url, ""))
        if text:
            self._populated.add("playing")
        idx = self.index(i, _PLAYING_COL)
        self.dataChanged.emit(idx, idx, [Qt.DisplayRole, SORT_ROLE, FILTER_ROLE])

    def row_at(self, r: int) -> dict | None:
        return self._rows[r] if 0 <= r < len(self._rows) else None

    # ---- Qt model API ----
    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._cols)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and 0 <= section < len(self._cols):
            if role == Qt.DisplayRole:
                return self._cols[section][0]
            if role == Qt.ToolTipRole:
                return (f"{self._cols[section][0]}\nClick to sort · then type to jump to a row\n"
                        "Right-click to choose fields · drag to reorder")
        return None

    def data(self, index, role=Qt.DisplayRole):
        if role not in _HANDLED_ROLES or not index.isValid():
            return None
        r, c = index.row(), index.column()
        if not (0 <= r < len(self._rows) and 0 <= c < len(self._cols)):
            return None
        if role == FILTER_ROLE:
            return self.ensure_search()[r]
        row = self._rows[r]
        key = self._cols[c][1]
        if role == Qt.DisplayRole:
            return self._display(row, key)
        if role == Qt.DecorationRole:
            return self.icon_provider(row) if key == "title" and self.icon_provider is not None else None
        if role == SORT_ROLE:
            return self.sort_value(row, key)
        if role == Qt.TextAlignmentRole:
            if key in _NUMERIC or self._types.get(key) in ("int", "float"):
                return int(Qt.AlignRight | Qt.AlignVCenter)
        return None
