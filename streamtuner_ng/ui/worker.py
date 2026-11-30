"""Bounded daemon workers with results delivered on the Qt UI thread."""
from __future__ import annotations

import heapq
import itertools
import sys
import threading
import time
import weakref
from concurrent.futures import CancelledError
from typing import Callable

from PySide6.QtCore import QCoreApplication, QObject, QThread, Qt, Signal, Slot

_alive_lock = threading.Lock()
_alive: set = set()
_quit_hooked = None


def _discard_alive(delivery) -> None:
    if delivery is None:
        return
    with _alive_lock:
        _alive.discard(delivery)


def _clear_alive() -> None:
    with _alive_lock:
        for delivery in list(_alive):
            try:
                delivery.callback = None
            except Exception:
                pass
        _alive.clear()


def _hook_about_to_quit(app) -> None:
    global _quit_hooked
    with _alive_lock:
        if _quit_hooked is app:
            return
        _quit_hooked = app
    try:
        app.aboutToQuit.connect(_clear_alive)
    except RuntimeError:
        pass


def _emit_result(delivery, result) -> None:
    try:
        delivery.done.emit(result)
    except RuntimeError:
        _discard_alive(delivery)
        try:
            delivery.callback = None
        except Exception:
            pass


class _Delivery(QObject):
    done = Signal(object)

    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        app = QCoreApplication.instance()
        if app is not None:
            _hook_about_to_quit(app)
            if QThread.currentThread() != app.thread():
                self.moveToThread(app.thread())
        self.done.connect(self.deliver, Qt.QueuedConnection)
        with _alive_lock:
            _alive.add(self)
        ref = weakref.ref(self)
        self.destroyed.connect(lambda *_args, r=ref: _discard_alive(r()))

    @Slot(object)
    def deliver(self, result):
        cb = self.callback
        self.callback = None
        try:
            if cb is not None:
                owner = getattr(cb, '__self__', None)
                if owner is None or not getattr(owner, '_closing', False):
                    cb(result)
        except RuntimeError:
            pass  # a window can be destroyed before a queued result arrives
        except Exception as exc:
            # Result payloads can contain credentials; do not dump them to logs.
            if sys.stderr is not None:
                try:
                    sys.stderr.write(f'Background result handler failed: {type(exc).__name__}\n')
                except OSError:
                    pass
        finally:
            self.callback = None
            _discard_alive(self)
            try:
                self.deleteLater()
            except RuntimeError:
                pass


class _QueueView:
    """Thin view over _Pool's heap and idle condition preserving queue inspection attributes."""

    def __init__(self, pool: _Pool):
        self._pool = pool
        self.all_tasks_done = pool._idle_cv

    @property
    def maxsize(self) -> int:
        return self._pool._maxsize

    @property
    def queue(self) -> list:
        return self._pool._heap

    @property
    def unfinished_tasks(self) -> int:
        return len(self._pool._heap) + self._pool._active

    def qsize(self) -> int:
        with self._pool._lock:
            return len(self._pool._heap)


class _Pool:
    def __init__(self, workers: int, name: str = 'work', maxsize: int = 128):
        self._limit = max(1, min(32, int(workers)))
        self._maxsize = max(1, int(maxsize))
        self._active = 0
        self._lock = threading.Lock()
        self._work_cv = threading.Condition(self._lock)
        self._idle_cv = threading.Condition(self._lock)
        self._heap: list = []
        self._sequence = itertools.count()
        self._thread_seq = itertools.count(1)
        self._threads: list[threading.Thread] = []
        self._name = name
        self._pending_keys: dict = {}
        self._closed = False
        self._queue = _QueueView(self)

    def setMaxThreadCount(self, count) -> None:
        with self._lock:
            self._limit = max(1, min(32, int(count)))
            self._ensure_workers_locked()
            self._work_cv.notify_all()

    def _ensure_workers_locked(self) -> None:
        if self._closed:
            return
        self._threads = [t for t in self._threads if t.is_alive()]
        target = min(self._limit, self._active + len(self._heap))
        while len(self._threads) < target:
            tid = next(self._thread_seq)
            thread = threading.Thread(target=self._run, daemon=True,
                                      name=f'{self._name}-{tid}')
            self._threads.append(thread)
            thread.start()

    def submit(self, fn, delivery, priority=0, cancelled=None, key=None, newest_first=False) -> None:
        external_cancelled = cancelled
        superseded = threading.Event()
        order = next(self._sequence)
        prio = int(priority)
        # Ordinary FIFO work (0) runs ahead of newest_first bursts (1) at equal priority so
        # scrolling icon requests can never starve normal tasks; newest_first still orders LIFO.
        nf = 1 if newest_first else 0
        seq = -order if newest_first else order
        item = (prio, nf, seq, fn, delivery, superseded, external_cancelled, key)
        cancelled_deliveries: list = []
        admitted = False
        closed = False
        with self._lock:
            if self._closed:
                closed = True
                cancelled_deliveries.append(delivery)
            else:
                index = next((i for i, queued in enumerate(self._heap)
                              if key is not None and queued[7] == key), None)
                if index is not None:
                    replaced = self._heap[index]
                    self._heap[index] = item
                    heapq.heapify(self._heap)
                    cancelled_deliveries.append(replaced[4])
                    admitted = True  # one unfinished job replaces another
                else:
                    # Purge cancelled tombstones before rejecting when the queue hits maxsize.
                    if len(self._heap) >= self._maxsize:
                        kept = []
                        for queued in self._heap:
                            q_sup, q_ext = queued[5], queued[6]
                            if q_sup.is_set() or (q_ext is not None and q_ext.is_set()):
                                cancelled_deliveries.append(queued[4])
                                if queued[7] is not None and self._pending_keys.get(queued[7]) is q_sup:
                                    self._pending_keys.pop(queued[7], None)
                            else:
                                kept.append(queued)
                        if len(kept) != len(self._heap):
                            self._heap[:] = kept
                            heapq.heapify(self._heap)
                    # If still full, evict the least-urgent unkeyed item when admitting more urgent work.
                    if len(self._heap) >= self._maxsize:
                        incoming_rank = (prio, nf, seq)
                        victim_idx = None
                        victim_rank = None
                        for i, queued in enumerate(self._heap):
                            if queued[7] is not None:
                                continue
                            q_rank = (queued[0], queued[1], queued[2])
                            if incoming_rank < q_rank and (victim_rank is None or q_rank > victim_rank):
                                victim_rank = q_rank
                                victim_idx = i
                        if victim_idx is not None:
                            evicted = self._heap.pop(victim_idx)
                            heapq.heapify(self._heap)
                            cancelled_deliveries.append(evicted[4])
                    if len(self._heap) < self._maxsize:
                        heapq.heappush(self._heap, item)
                        admitted = True
                if admitted:
                    if key is not None:
                        previous = self._pending_keys.get(key)
                        if previous is not None:
                            previous.set()
                        self._pending_keys[key] = superseded
                    self._ensure_workers_locked()
                    self._work_cv.notify()
        for dead in cancelled_deliveries:
            _emit_result(dead, CancelledError())
        if not admitted and not closed:
            _emit_result(delivery, TimeoutError('Background queue is full; try again shortly'))

    def _run(self) -> None:
        me = threading.current_thread()
        try:
            while True:
                with self._lock:
                    while True:
                        if self._closed:
                            if me in self._threads:
                                self._threads.remove(me)
                            return
                        if len(self._threads) > self._limit:
                            if me in self._threads:
                                self._threads.remove(me)
                            if self._heap:
                                self._work_cv.notify()
                            return  # retire surplus worker cleanly without popping queued jobs
                        if self._heap and self._active < self._limit:
                            item = heapq.heappop(self._heap)
                            self._active += 1
                            break
                        self._work_cv.wait()
                _prio, _nf, _seq, fn, delivery, superseded, external_cancelled, key = item
                try:
                    if superseded.is_set() or (external_cancelled is not None and external_cancelled.is_set()):
                        result = CancelledError()
                    else:
                        try:
                            result = fn()
                        except BaseException as exc:
                            result = exc
                    _emit_result(delivery, result)
                finally:
                    with self._lock:
                        self._active -= 1
                        if key is not None and self._pending_keys.get(key) is superseded:
                            self._pending_keys.pop(key, None)
                        if self._heap and self._active < self._limit and not self._closed:
                            self._work_cv.notify()
                        if not self._heap and self._active == 0:
                            self._idle_cv.notify_all()
        finally:
            with self._lock:
                if me in self._threads:
                    self._threads.remove(me)

    def drain(self, timeout: float | None = 5.0) -> bool:
        with self._lock:
            return self._idle_cv.wait_for(lambda: not self._heap and self._active == 0, timeout)

    def shutdown(self, wait: bool = False, timeout: float = 2.0) -> None:
        pending: list = []
        with self._lock:
            self._closed = True
            while self._heap:
                pending.append(self._heap.pop()[4])
            self._pending_keys.clear()
            threads = list(self._threads)
            self._work_cv.notify_all()
            self._idle_cv.notify_all()
        for delivery in pending:
            _emit_result(delivery, CancelledError())
        if wait:
            deadline = time.monotonic() + timeout
            for thread in threads:
                remaining = deadline - time.monotonic()
                if remaining > 0 and thread.is_alive():
                    thread.join(remaining)


_pool_lock = threading.Lock()
_default_pool = None
_playback_pool = None
_io_pool = None
_cache_pool = None
_credentials_pool = None
_io_threads = 4


def run_async(fn: Callable, on_done: Callable, pool=None, priority: int = 0,
              cancelled: threading.Event | None = None, newest_first: bool = False) -> None:
    """Queue work; lower numeric priority is dispatched first."""
    global _default_pool
    if pool is None:
        with _pool_lock:
            if _default_pool is None:
                _default_pool = _Pool(8, 'work')
            pool = _default_pool
    pool.submit(fn, _Delivery(on_done), priority=priority, cancelled=cancelled, newest_first=newest_first)


def run_playback(fn: Callable, on_done: Callable, cancelled: threading.Event | None = None) -> None:
    """Run latency-sensitive resolve/play work in its own bounded pool."""
    global _playback_pool
    with _pool_lock:
        if _playback_pool is None:
            _playback_pool = _Pool(2, 'playback')
        pool = _playback_pool
    pool.submit(fn, _Delivery(on_done), priority=0, cancelled=cancelled)


def run_io(fn: Callable, on_done: Callable, cancelled: threading.Event | None = None,
           priority: int = 0, newest_first: bool = False) -> None:
    global _io_pool
    with _pool_lock:
        if _io_pool is None:
            _io_pool = _Pool(_io_threads, 'io')
        pool = _io_pool
    run_async(fn, on_done, pool=pool, cancelled=cancelled, priority=priority, newest_first=newest_first)


def run_cache(fn: Callable, on_done: Callable, key=None,
              cancelled: threading.Event | None = None) -> None:
    """Serialize disk cache work independently of slow network artwork requests."""
    global _cache_pool
    with _pool_lock:
        if _cache_pool is None:
            _cache_pool = _Pool(1, 'cache')
        pool = _cache_pool
    pool.submit(fn, _Delivery(on_done), priority=0, cancelled=cancelled, key=key)


def run_credentials(fn: Callable, on_done: Callable) -> None:
    """Keep accepted credential reads/writes ordered across dialogs off the GUI."""
    global _credentials_pool
    with _pool_lock:
        if _credentials_pool is None:
            _credentials_pool = _Pool(1, 'credentials')
        pool = _credentials_pool
    pool.submit(fn, _Delivery(on_done), priority=0)


def drain_cache(timeout: float = 5.0) -> bool:
    """Finish queued disk work after the UI closes, without waiting on network jobs."""
    with _pool_lock:
        pool = _cache_pool
    return True if pool is None else pool.drain(timeout)


def drain_credentials(timeout: float = 5.0) -> bool:
    """Finish queued credential reads/writes after the UI closes."""
    with _pool_lock:
        pool = _credentials_pool
    return True if pool is None else pool.drain(timeout)


def shutdown_pools(wait: bool = False, timeout: float = 2.0) -> None:
    """Stop all worker pools and cancel unstarted queued work (call after draining)."""
    global _default_pool, _playback_pool, _io_pool, _cache_pool, _credentials_pool
    with _pool_lock:
        pools = [p for p in (_default_pool, _playback_pool, _io_pool, _cache_pool, _credentials_pool)
                 if p is not None]
        _default_pool = _playback_pool = _io_pool = _cache_pool = _credentials_pool = None
    for pool in pools:
        pool.shutdown(wait=wait, timeout=timeout)


def set_io_threads(n: int) -> None:
    global _io_threads
    with _pool_lock:
        _io_threads = max(1, min(32, int(n)))
        pool = _io_pool
    if pool is not None:
        pool.setMaxThreadCount(_io_threads)
