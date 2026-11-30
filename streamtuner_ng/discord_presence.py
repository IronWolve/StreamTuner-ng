"""Opt-in Discord presence; bounded IPC stays on a dedicated daemon thread."""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import queue
import socket
import struct
import sys
import tempfile
import threading
import time

DISCORD_APP_ID = "1511972697310105722"  # public application ID, not a credential
_MAX_IPC_FRAME = 1 << 20
_MAX_CONTROL_FRAMES = 16


def _probe_ipc_path(path: str) -> bool:
    try:
        if sys.platform == "win32":
            with open(path):
                return True
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.0)
            client.connect(path)
            return True
    except OSError:
        return False


def _find_ipc_path(pipe=None) -> str | None:
    """Locate a live Discord IPC socket/pipe without aborting on stale sockets."""
    ipc = f"discord-ipc-{pipe}" if pipe is not None else "discord-ipc-"
    if sys.platform in ("linux", "darwin"):
        uid_dir = f"/run/user/{os.getuid()}" if hasattr(os, "getuid") else ""
        tempdir = (
            os.environ.get("XDG_RUNTIME_DIR")
            or (uid_dir if uid_dir and os.path.exists(uid_dir) else tempfile.gettempdir())
        )
        subpaths = (
            ".",
            "..",
            "snap.discord",
            "app/com.discordapp.Discord",
            "app/com.discordapp.DiscordCanary",
        )
    elif sys.platform == "win32":
        tempdir = r"\\?\pipe"
        subpaths = (".",)
    else:
        return None
    for sub in subpaths:
        full_path = os.path.abspath(os.path.join(tempdir, sub))
        if sys.platform != "win32" and not os.path.isdir(full_path):
            continue
        try:
            with os.scandir(full_path) as it:
                entries = sorted(
                    (e.path for e in it if e.name.startswith(ipc)),
                )
        except OSError:
            continue
        for candidate in entries:
            if _probe_ipc_path(candidate):
                return candidate
    return None


def _build_safe_presence_class(base_cls):
    """Wrap pypresence's AioPresence with readexactly framing, PING/CLOSE handling, and stale-socket tolerance."""
    from pypresence.exceptions import DiscordError, DiscordNotFound, InvalidID, PipeClosed, ResponseTimeout, ServerError
    from pypresence.payloads import Payload

    class _SafeAioPresence(base_cls):
        def send_data(self, op: int, payload):
            if isinstance(payload, Payload):
                payload = payload.data
            encoded = json.dumps(payload).encode("utf-8")
            if self.sock_writer is None:
                raise PipeClosed
            self.sock_writer.write(struct.pack("<II", op, len(encoded)) + encoded)

        async def _read_frame(self):
            if self.sock_reader is None:
                raise PipeClosed
            try:
                preamble = await asyncio.wait_for(
                    self.sock_reader.readexactly(8), self.response_timeout
                )
                op, length = struct.unpack("<II", preamble)
                if length > _MAX_IPC_FRAME:
                    raise PipeClosed
                raw = await asyncio.wait_for(
                    self.sock_reader.readexactly(length), self.response_timeout
                )
            except (asyncio.IncompleteReadError, BrokenPipeError, ConnectionResetError, OSError, struct.error):
                raise PipeClosed
            except asyncio.TimeoutError:
                raise ResponseTimeout
            return op, raw

        async def read_output(self):
            for _ in range(_MAX_CONTROL_FRAMES):
                op, raw = await self._read_frame()
                if op == 3:  # PING -> reply with Op 4 PONG carrying the same payload
                    if self.sock_writer is None:
                        raise PipeClosed
                    self.sock_writer.write(struct.pack("<II", 4, len(raw)) + raw)
                    continue
                if op == 2:  # CLOSE
                    raise PipeClosed
                if op != 1:
                    continue
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    raise PipeClosed
                if isinstance(payload, dict) and payload.get("evt") == "ERROR":
                    data = payload.get("data") or {}
                    raise ServerError(data.get("message", "Discord IPC error"))
                return payload
            raise PipeClosed

        async def handshake(self):
            ipc_path = _find_ipc_path(self.pipe)
            if not ipc_path:
                raise DiscordNotFound
            await self.create_reader_writer(ipc_path)
            self.send_data(0, {"v": 1, "client_id": self.client_id})
            data = await self.read_output()
            if isinstance(data, dict) and "code" in data:
                if data.get("message") == "Invalid Client ID":
                    raise InvalidID
                raise DiscordError(data["code"], data.get("message", ""))
            if self._events_on and self.sock_reader is not None:
                self.sock_reader.feed_data = self.on_event

    return _SafeAioPresence


def _close_rpc(rpc, loop) -> None:
    """Close socket/pipe cleanly before closing the event loop; mock-safe."""
    if rpc is not None:
        writer = getattr(rpc, "sock_writer", None)
        is_real_writer = (
            writer is not None
            and (isinstance(writer, (asyncio.StreamWriter, asyncio.BaseTransport))
                 or inspect.iscoroutinefunction(getattr(writer, "wait_closed", None)))
        )
        if is_real_writer and loop is not None and not loop.is_closed():
            try:
                if hasattr(rpc, "send_data"):
                    rpc.send_data(2, {"v": 1, "client_id": getattr(rpc, "client_id", "")})
            except Exception:
                pass
            try:
                writer.close()
                wait_closed = getattr(writer, "wait_closed", None)
                if inspect.iscoroutinefunction(wait_closed):
                    loop.run_until_complete(asyncio.wait_for(wait_closed(), timeout=0.5))
            except Exception:
                pass
        else:
            try:
                rpc.close()
            except Exception:
                pass
    if loop is not None and not loop.is_closed():
        try:
            loop.close()
        except Exception:
            pass


class DiscordPresence:
    def __init__(self, client_id: str = ""):
        self.client_id = (client_id or "").strip()
        self._queue = queue.Queue(maxsize=1)
        self._lock = threading.Lock()
        self._thread = None
        self._closed = False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    @staticmethod
    def _fit(value: str) -> str | None:
        text = (value or "").strip()
        return text[:128] if len(text) >= 2 else None

    def _submit(self, item):
        with self._lock:
            if self._closed or not self.client_id:
                return
            self._replace_pending(item)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name='discord-presence', daemon=True)
                self._thread.start()

    def _replace_pending(self, item):
        try:
            previous = self._queue.get_nowait()
            self._queue.task_done()
        except queue.Empty:
            previous = None
        if (previous and previous[0] == 'UPDATE' and previous[3]
                and item[0] == 'UPDATE' and not item[3]):
            item = (item[0], item[1], item[2], True)
        self._queue.put_nowait(item)

    def update(self, details: str, state: str, reset_elapsed: bool = False) -> None:
        self._submit(('UPDATE', self._fit(details), self._fit(state), reset_elapsed))

    def clear(self) -> None:
        self._submit(('CLEAR',))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._thread is not None:
                self._replace_pending(('CLOSE',))

    def _run(self):
        rpc = loop = None
        started = last = None
        while True:
            item = self._queue.get()
            try:
                if item[0] in ('CLEAR', 'CLOSE'):
                    started = last = None
                    if rpc is not None and loop is not None:
                        loop.run_until_complete(asyncio.wait_for(rpc.clear(), timeout=5))
                else:
                    if rpc is None:
                        from pypresence import AioPresence
                        loop = asyncio.new_event_loop()
                        asyncio.set_event_loop(loop)
                        cls = (
                            _build_safe_presence_class(AioPresence)
                            if isinstance(AioPresence, type)
                            and getattr(AioPresence, "__module__", "").startswith("pypresence")
                            else AioPresence
                        )
                        rpc = cls(self.client_id, loop=loop, connection_timeout=5)
                        loop.run_until_complete(asyncio.wait_for(rpc.connect(), timeout=5))
                    if item[3] or started is None:
                        started = int(time.time())
                    payload = (item[1], item[2], started)
                    if payload != last:
                        loop.run_until_complete(asyncio.wait_for(
                            rpc.update(details=payload[0], state=payload[1], start=payload[2]), timeout=5))
                        last = payload
            except Exception:
                last = None
                _close_rpc(rpc, loop)
                rpc = None
                loop = None
            finally:
                self._queue.task_done()
            if item[0] == 'CLOSE':
                _close_rpc(rpc, loop)
                return
