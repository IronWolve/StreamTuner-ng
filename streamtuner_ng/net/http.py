"""Bounded, thread-local HTTP for public directories and automatic artwork."""
from __future__ import annotations

import http.cookiejar
import ipaddress
import json
import os
import queue
import socket
import ssl
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from functools import wraps
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.utils import DEFAULT_CA_BUNDLE_PATH, extract_zipped_paths
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.util.connection import create_connection
from urllib3.util.ssl_ import create_urllib3_context

from .. import APP_NAME, __version__
from ..security import redact_url, valid_url

USER_AGENT = f'{APP_NAME}/{__version__} (+https://github.com/IronWolve/StreamTuner-ng)'
BROWSER_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36'
DEFAULT_TIMEOUT = 8.0
MAX_BYTES = 32 << 20
MAX_TEXT_BYTES = 4 << 20
MAX_THREAD_SESSIONS = 32
MAX_REDIRECTS = 5
MAX_RESOLVER_WORKERS = 12
MAX_RESOLVER_PENDING = 64
MAX_FANOUT_SCOPES = 64
DNS_CACHE_SIZE = 256
DNS_CACHE_TTL = 30.0

_BLOCKED_V6 = (
    ipaddress.IPv6Network('::/96'),
    ipaddress.IPv6Network('::ffff:0:0:0/96'),
    ipaddress.IPv6Network('64:ff9b:1::/48'),
    ipaddress.IPv6Network('fec0::/10'),
)
_NAT64_WKP = ipaddress.IPv6Network('64:ff9b::/96')

_SSL_CONTEXT_LOCK = threading.Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None


def _is_public_v4(ip: ipaddress.IPv4Address) -> bool:
    return ip.is_global and not ip.is_multicast


def _is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return _is_public_v4(ip)
    if ip.is_multicast or not ip.is_global:
        return False
    if ip.ipv4_mapped is not None:
        return _is_public_v4(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        return _is_public_v4(ip.sixtofour)
    if ip.teredo is not None:
        return all(_is_public_v4(part) for part in ip.teredo)
    if ip in _NAT64_WKP:
        return _is_public_v4(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return not any(ip in net for net in _BLOCKED_V6)


def _shared_ssl_context() -> ssl.SSLContext:
    global _SSL_CONTEXT
    ctx = _SSL_CONTEXT
    if ctx is not None:
        return ctx
    with _SSL_CONTEXT_LOCK:
        if _SSL_CONTEXT is None:
            ctx = create_urllib3_context(cert_reqs=ssl.CERT_REQUIRED)
            ctx.check_hostname = True
            ca_path = extract_zipped_paths(DEFAULT_CA_BUNDLE_PATH)
            if ca_path and os.path.isdir(ca_path):
                ctx.load_verify_locations(capath=ca_path)
            elif ca_path:
                ctx.load_verify_locations(cafile=ca_path)
            else:
                ctx.load_default_certs()
            _SSL_CONTEXT = ctx
        return _SSL_CONTEXT


class RequestCancelled(requests.RequestException):
    """Raised when a superseded provider request observes cooperative cancel."""


class RequestDeadlineExceeded(requests.Timeout):
    """Raised when a provider call's shared wall-clock deadline expires."""


_context_local = threading.local()

BACKGROUND_FANOUT = 3          # parallel fetches inside one background call (a user's own request may use more)
_gauge_lock = threading.Lock()
_gauge = {"now": 0, "peak": 0}


def _current_context():
    return getattr(_context_local, "request", None), getattr(_context_local, "session_key", None)


def is_background() -> bool:
    """True inside a background call (Reload all, the periodic refresh): it must not crowd out the music."""
    return bool(getattr(_context_local, "background", False))


@contextmanager
def thread_priority(low: bool = True):
    """Run this thread at the operating system's background priority (Windows: background mode, which also
    lowers its disk and network priority). Elsewhere a thread's priority cannot be raised back by an
    ordinary user, and the workers are shared, so nothing is changed there."""
    handle = None
    if low and sys.platform.startswith("win"):
        try:
            import ctypes
            kernel = ctypes.windll.kernel32
            kernel.GetCurrentThread.restype = ctypes.c_void_p
            kernel.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
            handle = kernel.GetCurrentThread()
            if not kernel.SetThreadPriority(handle, 0x00010000):      # THREAD_MODE_BACKGROUND_BEGIN
                handle = None
        except Exception:  # noqa: BLE001 — priority is a courtesy, never a failure
            handle = None
    try:
        yield
    finally:
        if handle is not None:
            try:
                ctypes.windll.kernel32.SetThreadPriority(handle, 0x00020000)   # THREAD_MODE_BACKGROUND_END
            except Exception:  # noqa: BLE001
                pass


def run_low(fn, *args, **kwargs):
    """Call ``fn`` at background priority (for lookups that are not provider calls)."""
    with thread_priority(True):
        return fn(*args, **kwargs)


def connections() -> tuple[int, int]:
    """(requests under way now, most at once since ``reset_connection_peak``). The player's own stream is not counted."""
    with _gauge_lock:
        return _gauge["now"], _gauge["peak"]


def reset_connection_peak() -> None:
    with _gauge_lock:
        _gauge["peak"] = _gauge["now"]


@contextmanager
def _counted():
    with _gauge_lock:
        _gauge["now"] += 1
        _gauge["peak"] = max(_gauge["peak"], _gauge["now"])
    try:
        yield
    finally:
        with _gauge_lock:
            _gauge["now"] -= 1


@contextmanager
def request_context(deadline: float | None, cancel_event=None, background: bool | None = None):
    """Apply a shared provider-call deadline and cancellation event in this thread."""
    previous_background = is_background()
    _context_local.background = previous_background if background is None else bool(background)
    try:
        with _request_context(deadline, cancel_event):
            yield
    finally:
        _context_local.background = previous_background


@contextmanager
def _request_context(deadline: float | None, cancel_event=None):
    previous, _key = _current_context()
    if previous is not None and previous[0] is not None:
        deadline = min(deadline, previous[0]) if deadline is not None else previous[0]
    if previous is not None and previous[1] is not None:
        cancel_event = previous[1] if cancel_event is None else (previous[1], cancel_event)
    _context_local.request = (deadline, cancel_event)
    try:
        yield
    finally:
        _context_local.request = previous


@contextmanager
def session_scope(key):
    """Keep cookies and connection pools isolated by provider identity."""
    _previous = getattr(_context_local, "session_key", None)
    _context_local.session_key = key
    try:
        yield
    finally:
        _context_local.session_key = _previous


def bind_request_context(fn):
    """Capture the current request/session context for a provider fanout task."""
    policy, key = _current_context()
    background = is_background()

    @wraps(fn)
    def wrapped(*args, **kwargs):
        old_policy, old_key = _current_context()
        old_background = is_background()
        _context_local.request = policy
        _context_local.session_key = key
        _context_local.background = background
        try:
            with thread_priority(background):
                return fn(*args, **kwargs)
        finally:
            _context_local.request = old_policy
            _context_local.session_key = old_key
            _context_local.background = old_background

    return wrapped


def map_with_context(fn, values, max_workers: int):
    """Bounded ordered fanout on persistent, provider-scoped daemon workers."""
    items = list(values)
    if not items:
        return []
    count = max(1, min(int(max_workers), 32, len(items)))
    if is_background():
        count = min(count, BACKGROUND_FANOUT)
    results = queue.Queue()
    fanout_cancel = threading.Event()
    policy, key = _current_context()
    deadline, external_cancel = policy if policy is not None else (None, None)
    output = [None] * len(items)
    with request_context(deadline, (external_cancel, fanout_cancel)):
        bound = bind_request_context(fn)
    scope = key if key is not None else ("fanout", threading.get_ident())
    _fanout_pool.submit(scope, bound, items, count, results, fanout_cancel)
    remaining = len(items)
    try:
        while remaining:
            check_request_context()
            try:
                index, result = results.get(timeout=0.05)
            except queue.Empty:
                continue
            if isinstance(result, BaseException):
                fanout_cancel.set()
                raise result
            output[index] = result
            remaining -= 1
        return output
    except BaseException:
        fanout_cancel.set()
        raise


class _ContextFanoutPool:
    """Persistent bounded daemon lanes preserve per-provider HTTP pools across calls."""

    def __init__(self, workers: int = 32, max_pending: int = 2048):
        self.limit = workers
        self.max_pending = max_pending
        self.lock = threading.Lock()
        self.queues: list[queue.Queue] = []
        self.threads: list[threading.Thread] = []
        self.loads: list[int] = []
        self.scopes: OrderedDict[object, list[int]] = OrderedDict()
        self.pending = 0

    def submit(self, scope, fn, items, workers, results, cancel_event) -> None:
        with self.lock:
            if self.pending + len(items) > self.max_pending:
                raise RuntimeError("Provider fanout queue is full")
            lanes = self.scopes.get(scope)
            if lanes is None:
                lanes = []
                self.scopes[scope] = lanes
            self.scopes.move_to_end(scope)
            while len(self.scopes) > MAX_FANOUT_SCOPES:
                self.scopes.popitem(last=False)
            desired = min(workers, self.limit)
            while len(lanes) < desired and len(self.threads) < self.limit:
                lanes.append(self._new_lane())
            # A warmed pool can lend its existing workers to a new provider.
            # Keep the provider's established lanes for connection reuse, but
            # fill its requested width even when no more threads may be made.
            if len(lanes) < desired:
                available = sorted((lane for lane in range(len(self.threads)) if lane not in lanes),
                                   key=lambda lane: self.loads[lane])
                lanes.extend(available[:desired - len(lanes)])
            dispatch_lanes = lanes[:desired]
            batch: queue.SimpleQueue = queue.SimpleQueue()
            for index, value in enumerate(items):
                batch.put((index, value))
            self.pending += len(items)
            for lane in dispatch_lanes:
                self.queues[lane].put_nowait((fn, batch, results, cancel_event))
                self.loads[lane] += 1

    def _new_lane(self) -> int:
        lane = len(self.threads)
        jobs = queue.Queue(maxsize=self.max_pending)
        self.queues.append(jobs)
        self.loads.append(0)
        thread = threading.Thread(target=self._run, args=(lane,), daemon=True,
                                  name=f"provider-fanout-{lane + 1}")
        self.threads.append(thread)
        thread.start()
        return lane

    def _run(self, lane: int) -> None:
        jobs = self.queues[lane]
        while True:
            fn, batch, results, cancel_event = jobs.get()
            try:
                while True:
                    try:
                        index, value = batch.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        if cancel_event.is_set():
                            result = RequestCancelled("Provider fanout cancelled")
                        else:
                            try:
                                result = fn(value)
                            except BaseException as exc:
                                result = exc
                        results.put((index, result))
                    finally:
                        with self.lock:
                            self.pending -= 1
            finally:
                with self.lock:
                    self.loads[lane] -= 1
                jobs.task_done()


_fanout_pool = _ContextFanoutPool()


def check_request_context() -> None:
    policy, _key = _current_context()
    if policy is None:
        return
    deadline, cancel = policy
    events = []
    pending = [cancel]
    while pending:
        event = pending.pop()
        if isinstance(event, tuple):
            pending.extend(event)
        elif event is not None:
            events.append(event)
    if any(event is not None and event.is_set() for event in events):
        raise RequestCancelled("Provider request cancelled")
    if deadline is not None and time.monotonic() >= deadline:
        raise RequestDeadlineExceeded("Provider request deadline exceeded")


def sleep_with_context(seconds: float) -> None:
    """Sleep up to ``seconds`` while honoring cooperative cancellation and deadlines."""
    check_request_context()
    remaining = float(seconds)
    if remaining <= 0:
        return
    end = time.monotonic() + remaining
    while True:
        check_request_context()
        left = end - time.monotonic()
        if left <= 0:
            return
        policy, _key = _current_context()
        if policy is not None and policy[0] is not None:
            ctx_left = policy[0] - time.monotonic()
            if ctx_left <= 0:
                raise RequestDeadlineExceeded("Provider request deadline exceeded")
            left = min(left, ctx_left)
        time.sleep(min(0.05, left))


def _bounded_timeout(timeout):
    check_request_context()
    policy, _key = _current_context()
    if policy is None or policy[0] is None:
        return timeout
    remaining = max(0.001, policy[0] - time.monotonic())
    if timeout is None:
        return remaining
    if isinstance(timeout, tuple):
        return tuple(remaining if value is None else min(float(value), remaining) for value in timeout)
    return min(float(timeout), remaining)


class _ResolveJob:
    def __init__(self, host: str, port: int, cache_key: str):
        self.host = host
        self.port = port
        self.cache_key = cache_key
        self.done = threading.Event()
        self.result: list[str] | None = None
        self.error: BaseException | None = None


class _PublicResolver:
    """Bounded daemon DNS workers with dedicated foreground lanes; callers keep their own deadline/cancel."""

    def __init__(self, workers: int = MAX_RESOLVER_WORKERS,
                 max_pending: int = MAX_RESOLVER_PENDING):
        fg_workers = max(1, workers // 2)
        bg_workers = max(1, workers - fg_workers)
        self.fg_jobs: queue.Queue[_ResolveJob] = queue.Queue(maxsize=max_pending)
        self.bg_jobs: queue.Queue[_ResolveJob] = queue.Queue(maxsize=max_pending)
        self.lock = threading.Lock()
        self.fg_inflight: dict[str, _ResolveJob] = {}
        self.bg_inflight: dict[str, _ResolveJob] = {}
        self.cache: OrderedDict[str, tuple[float, list[str]]] = OrderedDict()
        self.threads = []
        for index in range(fg_workers):
            thread = threading.Thread(
                target=self._run, args=(self.fg_jobs, self.fg_inflight), daemon=True,
                name=f"public-dns-fg-{index + 1}",
            )
            self.threads.append(thread)
            thread.start()
        for index in range(bg_workers):
            thread = threading.Thread(
                target=self._run, args=(self.bg_jobs, self.bg_inflight), daemon=True,
                name=f"public-dns-bg-{index + 1}",
            )
            self.threads.append(thread)
            thread.start()

    @staticmethod
    def _normalize_host(host: str) -> str:
        lowered = host.lower()
        return lowered.rstrip(".") or lowered

    @staticmethod
    def _resolve(host: str, port: int) -> list[str]:
        addresses = list(dict.fromkeys(
            item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ))
        if not addresses or any(not _is_public_ip(address) for address in addresses):
            raise OSError('Automatic directory/artwork requests require a public network address')
        return addresses

    def _run(self, jobs: queue.Queue[_ResolveJob], inflight: dict[str, _ResolveJob]):
        while True:
            job = jobs.get()
            key = job.cache_key
            try:
                addresses = self._resolve(job.host, job.port)
                job.result = addresses
                with self.lock:
                    self.cache[key] = (time.monotonic() + DNS_CACHE_TTL, addresses)
                    self.cache.move_to_end(key)
                    while len(self.cache) > DNS_CACHE_SIZE:
                        self.cache.popitem(last=False)
            except BaseException as exc:
                job.error = exc
            finally:
                with self.lock:
                    if inflight.get(key) is job:
                        del inflight[key]
                job.done.set()
                jobs.task_done()

    def addresses(self, host: str, port: int, timeout=None) -> list[str]:
        check_request_context()
        policy, session_key = _current_context()
        ctx_deadline = policy[0] if policy is not None else None
        if timeout is None:
            req_timeout = DEFAULT_TIMEOUT
        elif isinstance(timeout, tuple):
            req_timeout = float(timeout[0]) if timeout and timeout[0] is not None else DEFAULT_TIMEOUT
        else:
            req_timeout = float(timeout)
        now = time.monotonic()
        req_deadline = now + max(0.001, req_timeout)
        deadline = min(ctx_deadline, req_deadline) if ctx_deadline is not None else req_deadline
        key = self._normalize_host(host)
        foreground = session_key is not None and not is_background()
        jobs = self.fg_jobs if foreground else self.bg_jobs
        inflight = self.fg_inflight if foreground else self.bg_inflight
        with self.lock:
            cached = self.cache.get(key)
            if cached is not None:
                expires, addresses = cached
                if expires > now:
                    self.cache.move_to_end(key)
                    return list(addresses)
                del self.cache[key]
            job = inflight.get(key)
            if job is None:
                job = _ResolveJob(host, port, key)
                inflight[key] = job
                try:
                    jobs.put_nowait(job)
                except queue.Full:
                    del inflight[key]
                    raise requests.Timeout("Public DNS resolver queue is full")
        while not job.done.is_set():
            check_request_context()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if ctx_deadline is not None and time.monotonic() >= ctx_deadline:
                    raise RequestDeadlineExceeded("Public DNS resolution exceeded request deadline")
                raise requests.Timeout("Public DNS resolution timed out")
            job.done.wait(min(0.05, remaining))
        check_request_context()
        if job.error is not None:
            if isinstance(job.error, (KeyboardInterrupt, SystemExit)):
                raise OSError("Public DNS resolution failed") from job.error
            raise job.error
        return list(job.result or ())


_public_resolver = _PublicResolver()


def public_addresses(host: str, port: int, timeout=None) -> list[str]:
    """Resolve once and connect to checked IPs, preventing DNS rebinding."""
    return _public_resolver.addresses(host, port, timeout=timeout)


class _PublicConnection:
    def _new_conn(self):
        check_request_context()
        last = None
        for address in public_addresses(self.host, self.port, timeout=self.timeout):
            check_request_context()
            conn_timeout = _bounded_timeout(self.timeout)
            if isinstance(conn_timeout, tuple):
                conn_timeout = conn_timeout[0]
            try:
                return create_connection((address, self.port), conn_timeout,
                                         self.source_address, self.socket_options)
            except OSError as exc:
                check_request_context()
                last = exc
        raise OSError('Unable to connect to the public host') from last


class _HTTP(_PublicConnection, HTTPConnection):
    pass


class _HTTPS(_PublicConnection, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTP


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPS


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        kwargs.setdefault('ssl_context', _shared_ssl_context())
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {'http': _HTTPPool, 'https': _HTTPSPool}

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
        if verify is True and not cert and host_params.get('scheme') == 'https':
            pool_kwargs['cert_reqs'] = 'CERT_REQUIRED'
            pool_kwargs.pop('ca_certs', None)
            pool_kwargs.pop('ca_cert_dir', None)
            pool_kwargs['ssl_context'] = _shared_ssl_context()
        return host_params, pool_kwargs

    def cert_verify(self, conn, url, verify, cert):
        if url.lower().startswith('https') and verify is True and not cert:
            conn.cert_reqs = 'CERT_REQUIRED'
            conn.ca_certs = None
            conn.ca_cert_dir = None
            conn.ssl_context = _shared_ssl_context()
            conn_kw = getattr(conn, 'conn_kw', None)
            if isinstance(conn_kw, dict):
                conn_kw.pop('ca_certs', None)
                conn_kw.pop('ca_cert_dir', None)
                conn_kw['ssl_context'] = conn.ssl_context
            return
        super().cert_verify(conn, url, verify, cert)


class _NoCookiePolicy(http.cookiejar.CookiePolicy):
    netscape = True
    rfc2965 = False
    hide_cookie2 = True

    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        return False

    def domain_return_ok(self, domain, request):
        return False

    def path_return_ok(self, path, request):
        return False


class _Session(requests.Session):
    def __init__(self, *, allow_cookies: bool = True):
        super().__init__()
        self._allow_cookies = bool(allow_cookies)
        if not self._allow_cookies:
            self.cookies.set_policy(_NoCookiePolicy())
        # Do not attach personal .netrc or ambient proxy credentials to directory URLs.
        self.trust_env = False
        self.headers.update({'User-Agent': USER_AGENT, 'Accept': '*/*', 'Accept-Encoding': 'gzip, deflate'})
        adapter = _PublicAdapter()
        self.mount('http://', adapter)
        self.mount('https://', adapter)

    def request(self, method, url, **kwargs):
        follow = kwargs.pop('allow_redirects', True)
        kwargs.setdefault('timeout', DEFAULT_TIMEOUT)
        if kwargs['timeout'] is None:
            kwargs['timeout'] = DEFAULT_TIMEOUT
        kwargs['stream'] = True
        if kwargs.get('proxies') or kwargs.get('auth') or kwargs.get('verify') is False:
            raise ValueError('Automatic fetches do not accept proxy/auth/TLS overrides')
        try:
            for attempt in range(MAX_REDIRECTS + 1):
                check_request_context()
                if not valid_url(url, web=True):
                    raise ValueError('Invalid HTTP URL')
                try:
                    request_kwargs = dict(kwargs)
                    request_kwargs['timeout'] = _bounded_timeout(request_kwargs['timeout'])
                    with _counted():
                        response = super().request(method, url, allow_redirects=False, **request_kwargs)
                except (RequestCancelled, RequestDeadlineExceeded):
                    raise
                except (requests.RequestException, OSError) as exc:
                    check_request_context()
                    raise requests.RequestException(f'{type(exc).__name__} fetching {redact_url(url)}') from None
                if not follow or not response.is_redirect:
                    return response
                location = (response.headers.get('Location') or '').strip()
                if not location:
                    return response
                target = urljoin(response.url, location)
                status = response.status_code
                response.close()
                if attempt == MAX_REDIRECTS:
                    raise requests.TooManyRedirects('Too many redirects')
                src_parts = urlsplit(url)
                dst_parts = urlsplit(target)
                src_scheme = src_parts.scheme.lower()
                dst_scheme = dst_parts.scheme.lower()
                if src_scheme == 'https' and dst_scheme != 'https':
                    raise ValueError('HTTPS redirect downgrade blocked')
                if not valid_url(target, web=True):
                    raise ValueError('Invalid HTTP URL')
                src_origin = (src_scheme, (src_parts.hostname or '').lower(),
                              src_parts.port or (443 if src_scheme == 'https' else 80))
                dst_origin = (dst_scheme, (dst_parts.hostname or '').lower(),
                              dst_parts.port or (443 if dst_scheme == 'https' else 80))
                if src_origin != dst_origin:
                    kwargs['headers'] = {k: v for k, v in (kwargs.get('headers') or {}).items()
                                         if k.lower() not in ('authorization', 'cookie', 'proxy-authorization')}
                kwargs.pop('params', None)
                if status == 303 or (status in (301, 302) and method.upper() == 'POST'):
                    method = 'GET'
                    kwargs.pop('data', None)
                    kwargs.pop('json', None)
                url = target
        finally:
            if not self._allow_cookies:
                self.cookies.clear()


class _ThreadSession:
    def __init__(self):
        self.local = threading.local()

    def current_session(self):
        """Return this thread's provider-scoped Session (also useful to adapters)."""
        sessions = getattr(self.local, 'sessions', None)
        if sessions is None:
            sessions = self.local.sessions = OrderedDict()
        key = getattr(_context_local, 'session_key', None)
        anonymous = key is None
        if anonymous:
            key = ('thread', threading.get_ident())
        if key not in sessions:
            sessions[key] = _Session(allow_cookies=not anonymous)
        sessions.move_to_end(key)
        while len(sessions) > MAX_THREAD_SESSIONS:
            _old_key, old_session = sessions.popitem(last=False)
            old_session.close()
        return sessions[key]

    def __getattr__(self, name):
        return getattr(self.current_session(), name)


session = _ThreadSession()


def _read(method, url, *, timeout=DEFAULT_TIMEOUT, max_bytes=MAX_BYTES, **kwargs):
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError('A positive response-size limit is required')
    if timeout is None:
        base_timeout = DEFAULT_TIMEOUT
    elif isinstance(timeout, tuple):
        parts = [float(v) for v in timeout if v is not None]
        base_timeout = max(parts) if parts else DEFAULT_TIMEOUT
    else:
        base_timeout = float(timeout)
    started = time.monotonic()
    elapsed_limit = max(10.0, base_timeout * 2.0)
    policy, _key = _current_context()
    if policy is not None and policy[0] is not None:
        elapsed_limit = min(elapsed_limit, max(0.0, policy[0] - started))
    response = session.request(method, url, timeout=timeout, **kwargs)
    try:
        response.raise_for_status()
        declared = (response.headers.get('Content-Length') or '').strip()
        if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:
            raise ValueError('Response exceeds the size limit')
        chunks, total = [], 0
        for chunk in response.iter_content(8192):
            check_request_context()
            total += len(chunk)
            if total > max_bytes:
                raise ValueError('Response exceeds the size limit')
            if time.monotonic() - started > elapsed_limit:
                check_request_context()
                raise requests.Timeout('Response exceeded the download time limit')
            chunks.append(chunk)
        encoding = response.encoding if 'charset=' in response.headers.get('Content-Type', '').lower() else None
        return b''.join(chunks), encoding
    except (RequestCancelled, RequestDeadlineExceeded):
        raise
    except (requests.RequestException, OSError) as exc:
        check_request_context()
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        detail = f' (HTTP {status})' if isinstance(status, int) else ''
        raise requests.RequestException(f'{type(exc).__name__}{detail} fetching {redact_url(url)}') from None
    finally:
        response.close()


def get_json(url, params=None, timeout=DEFAULT_TIMEOUT):
    data, _encoding = _read('GET', url, params=params or {}, timeout=timeout)
    return json.loads(data)


def get_text(url, params=None, headers=None, timeout=DEFAULT_TIMEOUT, max_bytes=MAX_TEXT_BYTES):
    data, encoding = _read('GET', url, params=params or {}, headers=headers or {}, timeout=timeout, max_bytes=max_bytes)
    if not encoding:
        try:
            return data.decode('utf-8')
        except UnicodeDecodeError:
            from charset_normalizer import from_bytes
            detected = from_bytes(data).best()
            return str(detected) if detected is not None else data.decode('utf-8', errors='replace')
    try:
        return data.decode(encoding, errors='replace')
    except LookupError:
        return data.decode('utf-8', errors='replace')


def get_bytes(url, timeout=DEFAULT_TIMEOUT, max_bytes=MAX_BYTES):
    return _read('GET', url, timeout=timeout, max_bytes=max_bytes)[0]


def post_json(url, data=None, headers=None, timeout=DEFAULT_TIMEOUT):
    body, _encoding = _read('POST', url, data=data or {}, headers=headers or {}, timeout=timeout)
    return json.loads(body)
