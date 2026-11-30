"""View -> Reload all: fetch every saved list of every enabled feed again, in the background.

The open list is reloaded the way F5 does it; then each enabled feed's category list and each of its
saved lists are fetched, two at a time (one at a time, with a short pause, while music plays), and
the feeds take turns: two lists of one feed are never fetched together. Lists a feed cannot give keep
their saved copy. The status line counts the progress and the connections under way, and ends with a
summary once the open list has loaded.
"""

from __future__ import annotations

import threading
import time
from collections import deque

from PySide6.QtCore import QTimer

from ..net.http import connections, reset_connection_peak
from .worker import run_async, run_cache

PARALLEL = 2
PAUSE_WHILE_PLAYING_MS = 1000


class EitherEvent:
    """Reads as set when either of two events is: a fetch stops for its own feed's reasons or for this run's."""

    def __init__(self, first, second) -> None:
        self._first, self._second = first, second

    def is_set(self) -> bool:
        return self._first.is_set() or self._second.is_set()


class ReloadAll:
    def __init__(self, window) -> None:
        self.w = window
        self.running = False
        self.cancelled = False
        self.stop = threading.Event()               # set by Cancel and at quit: fetches under way stop too
        self._pumping = False
        self._again = False
        self._run_id = 0
        self._planning = False
        self.queue: deque = deque()
        self.active = 0
        self.active_feeds: set[str] = set()
        self.active_jobs: dict[tuple[str, str], int | None] = {}
        self.total = self.queued = 0
        self.has_open = False
        self.done = 0
        self.refreshed = 0
        self._wait = QTimer(window)
        self._wait.setInterval(400)
        self._wait.timeout.connect(self._maybe_finish)
        self._pause = QTimer(window)
        self._pause.setSingleShot(True)
        self._pause.timeout.connect(self._pump)

    # ---- plan ----
    def lists(self, index=None) -> list[tuple[str, str]]:
        """[(feed id, list name)] to fetch: per enabled feed its category list, then each saved list
        (or its first category when nothing is saved yet). Favorites, History and Local are not fetched."""
        w = self.w
        enabled = [c.id for c in w.host.shown_channels()
                   if c.id not in w.INTERNAL_CHANNELS and not w.host.health[c.id].auto_disabled]
        saved: dict[str, list[str]] = {}
        entries = w.config.cache_index() if index is None else index
        for cid, cat, _age in entries:
            if cat != "__categories__":
                saved.setdefault(cid, []).append(cat)
        jobs: list[tuple[str, str]] = []
        for cid in enabled:
            jobs.append((cid, "__categories__"))
            lists = sorted(saved.get(cid, []))
            if not lists:
                cats = w._cat_cache.get(cid) or []
                lists = [cats[0]] if cats else []
            jobs.extend((cid, cat) for cat in lists)
        excluded: set[tuple[str, str]] = set()
        if w.current_channel and w.current_channel not in w.INTERNAL_CHANNELS:
            excluded.add((w.current_channel, "__categories__"))
            if w.current_category:
                excluded.add((w.current_channel, w.current_category))
                ch = w.host.channels.get(w.current_channel)
                if ch is not None and w.current_category == getattr(ch, "listeners_category", ""):
                    all_cat = getattr(ch, "all_category", "")
                    if all_cat:
                        excluded.add((w.current_channel, all_cat))
        return self._in_turns([job for job in jobs if job not in excluded])

    @staticmethod
    def _in_turns(jobs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """One list of each feed in turn (A1 B1 C1 A2 B2 ...), keeping each feed's own order."""
        per_feed: dict[str, list[tuple[str, str]]] = {}
        for job in jobs:
            per_feed.setdefault(job[0], []).append(job)
        turns: list[tuple[str, str]] = []
        while per_feed:
            for cid in list(per_feed):
                turns.append(per_feed[cid].pop(0))
                if not per_feed[cid]:
                    del per_feed[cid]
        return turns

    # ---- run ----
    def start(self) -> None:
        w = self.w
        if self.running:
            return
        self._run_id += 1
        run_id = self._run_id
        self.queue = deque()
        self.queued = 0
        self.has_open = bool(w.current_channel) and w.current_channel not in w.INTERNAL_CHANNELS
        self.total = 1 if self.has_open else 0
        self.done = self.refreshed = self.active = 0
        self.active_feeds.clear()
        self.active_jobs.clear()
        self.cancelled = False
        self._planning = True
        self.stop = threading.Event()
        self._pause.stop()
        self.running = True
        reset_connection_peak()
        if self.has_open:
            w._reload(ask_songs=False)                          # the open list, as F5 does it (no song hunt)
        w._cancel_button.setText("Cancel reload all")
        w._cancel_button.show()
        w.statusBar().showMessage("Reload all: scanning saved lists…")
        run_cache(w.config.cache_index, lambda result: self._on_index(run_id, result), cancelled=self.stop)

    def _on_index(self, run_id: int, result) -> None:
        if not self.running or run_id != self._run_id or self.w._closing:
            return
        self._planning = False
        if self.cancelled or self.stop.is_set() or isinstance(result, BaseException):
            self._wait.start()
            self._maybe_finish()
            return
        self.queue = deque(self.lists(index=result))
        self.queued = len(self.queue)
        self.total = self.queued + (1 if self.has_open else 0)   # the open list counts too
        self._progress()
        self._pump()
        self._wait.start()
        self._maybe_finish()

    def _release_active_jobs(self) -> None:
        active_jobs = getattr(self, "active_jobs", None)
        if not active_jobs:
            return
        release = getattr(self.w, "_release_bg_inflight", None)
        if callable(release):
            for key, jid in list(active_jobs.items()):
                release(key, jid)
        active_jobs.clear()

    def cancel(self) -> None:
        if not self.running:
            return
        self.cancelled = True
        self._planning = False
        self.stop.set()                             # lists already being fetched stop at once, not after their 45 s
        self._pause.stop()
        self.queue.clear()
        self._release_active_jobs()
        self.w.statusBar().showMessage("Reload all: cancelling…")
        if not self._wait.isActive():
            self._wait.start()

    def shutdown(self) -> None:
        """The window is closing (or cache is clearing): stop everything, silently."""
        self.cancelled = True
        self._planning = False
        self.stop.set()
        self._pause.stop()
        self.queue.clear()
        self._release_active_jobs()
        self.running = False
        self._wait.stop()
        if not getattr(self.w, "_closing", False):
            self.w._cancel_button.setText("Cancel loading")
            self.w._cancel_button.hide()

    def _limit(self) -> int:
        return 1 if self.w._music_playing() else PARALLEL

    def _next(self):
        """The first waiting list whose feed has no list under way (feeds take turns), or None."""
        for index, (cid, _cat) in enumerate(self.queue):
            if cid not in self.active_feeds:
                job = self.queue[index]
                del self.queue[index]
                return job
        return None

    def _pump(self) -> None:
        if self._pumping:                                       # a list that finishes at once calls back in here:
            self._again = True                                  # loop instead of nesting one call per list
            return
        self._pumping = True
        try:
            run_id = getattr(self, "_run_id", None)
            active_jobs = getattr(self, "active_jobs", None)
            while True:
                self._again = False
                while not self.cancelled and self.queue and self.active < self._limit():
                    job = self._next()
                    if job is None:
                        break                                   # every waiting feed is busy; a finish pumps again
                    cid, cat = job
                    self.active += 1
                    self.active_feeds.add(cid)
                    if cat == "__categories__":
                        self._categories(cid)
                    else:
                        if active_jobs is not None:
                            active_jobs[job] = None
                        jid = self.w._bg_refresh(
                            cid, cat,
                            lambda ok, c=cid, k=job, r=run_id: self._finished(ok, c, k, r),
                            also_cancel=self.stop,
                        )
                        if active_jobs is not None and job in active_jobs:
                            active_jobs[job] = jid
                if not self._again:
                    return
        finally:
            self._pumping = False

    def _finished(self, ok: bool, cid: str | None = None, key=None, run_id: int | None = None) -> None:
        if run_id is not None and run_id != getattr(self, "_run_id", run_id):
            return
        self.active = max(0, self.active - 1)
        if cid is not None:
            self.active_feeds.discard(cid)                          # the feed may take its next turn
        active_jobs = getattr(self, "active_jobs", None)
        if key is not None and active_jobs is not None:
            active_jobs.pop(key, None)
        self.done += 1
        self.refreshed += 1 if ok else 0
        if not self.cancelled:
            self._progress()
        if self.w._music_playing() and self.queue and not self.cancelled:
            pause = getattr(self, "_pause", None)
            if pause is not None:
                pause.start(PAUSE_WHILE_PLAYING_MS)                 # a breath between lists while music plays
            else:
                QTimer.singleShot(PAUSE_WHILE_PLAYING_MS, self._pump)
        else:
            self._pump()
        if hasattr(self, "_wait") and self.active == 0 and (not self.queue or self.cancelled):
            self._maybe_finish()

    def _categories(self, cid: str) -> None:
        w = self.w
        run_id = getattr(self, "_run_id", None)
        cancel = EitherEvent(w._cache_event(cid), self.stop)

        def fetch():
            return w.host.call(cid, "refresh_categories", timeout=45, cancel_event=cancel, background=True)

        def landed(result):
            if run_id is not None and run_id != getattr(self, "_run_id", run_id):
                return
            cats = list(result.data) if getattr(result, "ok", False) and result.data else None
            if cats and not w._closing and not self.cancelled and not cancel.is_set():
                changed = cats != w._cat_cache.get(cid)
                w._cat_cache[cid] = cats
                w._cat_ages[cid] = time.monotonic()
                run_cache(lambda: w.config.cache_save(cid, "__categories__", cats), lambda *_: None,
                          key=(cid, "__categories__"), cancelled=w._cache_event(cid))
                if cid == w.current_channel and changed:
                    w._fill_categories(cid, cats, preferred=w.current_category or None,
                                       fresh=False, preserve_view=True)
            self._finished(bool(cats), cid, None, run_id)
        run_async(fetch, landed, priority=10, cancelled=cancel)

    # ---- progress and end ----
    def _progress(self) -> None:
        now, peak = connections()
        busy = f"  ·  {now} connection{'s' if now != 1 else ''} now, most {peak}" if peak else ""
        self.w.statusBar().showMessage(f"Reload all: {self.done} of {self.total} lists done…{busy}")
        if self.running and (self.queue or self.active):
            self.w._cancel_button.setText("Cancel reload all")
            self.w._cancel_button.show()                         # a finished open list hides its own Cancel button

    def _open_list_loaded(self) -> bool:
        w = self.w
        return w._loading_key is None and not w._refreshing

    def _maybe_finish(self) -> None:
        if not self.running:
            self._wait.stop()
            return
        if getattr(self, "_planning", False):
            return
        if self.active or self.queue and not self.cancelled:
            return
        if not self._open_list_loaded():
            return                                              # the summary is the last word: wait for the open list
        self._wait.stop()
        self._pause.stop()
        self.running = False
        w = self.w
        w._cancel_button.setText("Cancel loading")
        w._cancel_button.hide()
        open_failed = bool(self.has_open and (not getattr(w, "_load_complete", True) or getattr(w, "_load_errors", ())))
        failed = max(0, self.queued - self.refreshed) + (1 if open_failed else 0)
        if self.cancelled:
            w.statusBar().showMessage(f"Reload all cancelled — {self.refreshed} lists refreshed", 20000)
        elif failed:
            w.statusBar().showMessage(f"Reload all finished — {self.total - failed} of {self.total} lists refreshed, "
                                      f"{failed} could not be (saved copies kept)", 20000)
        else:
            w.statusBar().showMessage(f"Reload all finished — all {self.total} lists refreshed", 20000)
