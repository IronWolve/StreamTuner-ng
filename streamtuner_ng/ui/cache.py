"""Bounded session catalog snapshots; authoritative user lists are never stored here."""
from collections import OrderedDict
from collections.abc import MutableMapping
import math
import time


def row_bytes(row) -> int:
    """Approximate memory footprint of one station row dictionary, including ``extra``."""
    total = 360
    for value in row.values():
        if isinstance(value, str):
            if value:
                total += 48 + (len(value) if value.isascii() else len(value) * 4)
        elif isinstance(value, dict):
            total += 240
            for ev in value.values():
                if isinstance(ev, str):
                    if ev:
                        total += 48 + (len(ev) if ev.isascii() else len(ev) * 4)
                elif ev is not None:
                    total += 28
    return total


def catalog_bytes(rows) -> int:
    """Total approximate memory footprint of a station list (safe to compute off the UI thread)."""
    return sum(map(row_bytes, rows))


class CatalogCache(MutableMapping):
    def __init__(self, max_rows=100_000, max_bytes=256 << 20, max_entries=24):
        self._entries = OrderedDict()
        self.max_rows, self.max_bytes, self.max_entries = max_rows, max_bytes, max_entries
        self.row_count = self.byte_count = 0

    def __getitem__(self, key):
        rows, stamp, cost = self._entries[key]
        self._entries.move_to_end(key)
        return rows

    def __setitem__(self, key, rows):
        self.put(key, rows)

    def put(self, key, rows, *, age=0, cost=None):
        if self.max_entries <= 0:
            return False
        rows = list(rows)
        if (cost is None or isinstance(cost, bool)
                or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0):
            cost = sum(map(row_bytes, rows))
        else:
            cost = int(cost)
        if len(rows) > self.max_rows or cost > self.max_bytes:
            return False  # preserve the last good in-memory snapshot on rejection
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age):
            stamp = float("-inf")
        else:
            stamp = time.monotonic() - max(0.0, float(age))
        if key in self._entries:
            del self[key]
        self._entries[key] = (rows, stamp, cost)
        self.row_count += len(rows)
        self.byte_count += cost
        while (len(self._entries) > self.max_entries or self.row_count > self.max_rows
               or self.byte_count > self.max_bytes):
            del self[next(iter(self._entries))]
        return True

    def peek(self, key, default=None):
        """Return cached rows without touching LRU recency."""
        entry = self._entries.get(key)
        return entry[0] if entry is not None else default

    def iter_source(self, cid):
        """Return [(key, rows, stamp)] for one source without touching LRU recency."""
        return [(key, entry[0], entry[1]) for key, entry in self._entries.items() if key[0] == cid]

    def items(self):
        """Snapshot of (key, rows) pairs without mutating LRU recency."""
        return [(key, entry[0]) for key, entry in self._entries.items()]

    def values(self):
        """Snapshot of cached row lists without mutating LRU recency."""
        return [entry[0] for entry in self._entries.values()]

    def age(self, key):
        entry = self._entries.get(key)
        return max(0, time.monotonic() - entry[1]) if entry else float('inf')

    def timestamp(self, key):
        entry = self._entries.get(key)
        return entry[1] if entry else float("-inf")

    def mark_stale(self, source):
        for key, (rows, stamp, cost) in list(self._entries.items()):
            if key[0] == source:
                self._entries[key] = (rows, float('-inf'), cost)

    def __delitem__(self, key):
        rows, stamp, cost = self._entries.pop(key)
        self.row_count -= len(rows)
        self.byte_count -= cost

    def __iter__(self):
        return iter(tuple(self._entries))

    def __len__(self):
        return len(self._entries)
